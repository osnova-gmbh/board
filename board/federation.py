"""SQLite Phase 3 multi-VPS federation: durable outbox worker, coalesced changes mirror, and opt-in quota digests.

Federation is completely disabled by default so standalone local single-board operation requires
zero external services, opens zero extra sockets, starts zero background loops, and adds zero
writes to board.db.

Credentials (Ed25519 private keys, gateway tokens) are isolated under ``data/runtime/`` (mode 0600),
never loaded inline from agent-readable ``board-settings.json``.
"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
import ipaddress
import json
import os
import pathlib
import re
import socket
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import urlsplit
import uuid

from . import config, drivers, federation_guard, store, tailnet
from .engines.caps import CLAUDE
from .db import IdempotencyConflict, SqliteBoardStore, parse_strict_utc, utc_stamp
from .federation_crypto import BOARD_ID_RE, DEFAULT_ROLE, FederationKeyStore
from .federation_transport import CompositeTransport, MasterLease, PeerTarget, RemoteTransport, TransportError

BOARD_SUMMARY_THREAD = "__BOARD__"
MAX_SYNC_PAGES = 50


class DispatchThrottledError(RuntimeError):
    """Raised by quota-aware dispatch when every peer board is throttled, over budget, or unreachable."""

    def __init__(self, decision: dict[str, Any]) -> None:
        self.decision = decision
        super().__init__(str(decision.get("reason") or "all_peers_throttled_or_unavailable"))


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


def _is_symlink_or_junction(path: pathlib.Path) -> bool:
    try:
        return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())
    except OSError:
        return True


def runtime_dir() -> pathlib.Path:
    return config.DATA / "runtime"


def runtime_keys_file() -> pathlib.Path:
    return runtime_dir() / "federation-keys.json"


def save_runtime_credentials(data: dict[str, Any], path: pathlib.Path | None = None) -> pathlib.Path:
    """Persist federation private keys and gateway tokens under data/runtime/ with 0600 permissions."""
    target = runtime_keys_file() if path is None else pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if _is_symlink_or_junction(target) or _is_symlink_or_junction(target.parent):
        raise OSError("refusing to write federation credentials through a symlink")
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(target)
    return target


def load_runtime_credentials(path: pathlib.Path | None = None) -> dict[str, Any]:
    """Read agent-isolated federation secrets from data/runtime/federation-keys.json."""
    target = runtime_keys_file() if path is None else pathlib.Path(path)
    if not target.exists():
        return {}
    if _is_symlink_or_junction(target) or _is_symlink_or_junction(target.parent):
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _read_runtime_key_file(raw_path: str) -> str:
    """Read a private key file ONLY if it resolves strictly inside data/runtime/ without symlinks."""
    if not raw_path:
        return ""
    candidate = pathlib.Path(raw_path)
    if not candidate.is_absolute():
        candidate = runtime_dir() / candidate
    if _is_symlink_or_junction(candidate):
        return ""
    try:
        rt_root = runtime_dir().resolve()
        resolved = candidate.resolve(strict=True)
    except OSError:
        return ""
    if rt_root not in resolved.parents:
        return ""
    try:
        return resolved.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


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
    node_private_key_b64: str = ""
    gateway_auth_token: str = ""
    max_concurrent_requests: int = 32
    request_timeout_s: float = 5.0
    poll_interval_s: float = 5.0
    outbox_interval_s: float = 1.0
    base_backoff_s: float = 1.0
    max_backoff_s: float = 60.0
    default_ttl_s: float = 3600.0
    peers: dict[str, PeerTarget] = field(default_factory=dict)
    candidate_id: str = ""
    lease: MasterLease | None = None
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


MODES = ("off", "master", "node")


def mode_of(raw: Any) -> str:
    """This board's place in a fleet as the Settings sheet shows it: "off", "master" (the main board) or "node"."""
    cfg = raw if isinstance(raw, dict) else {}
    mode = str(cfg.get("mode") or "").strip().lower()
    if mode in MODES:
        return mode
    if not cfg.get("enabled"):
        return "off"
    role = str(cfg.get("role") or "node").strip().lower()
    return "master" if role == "hybrid" else role if role in MODES else "off"


def load_config(
    raw: dict[str, Any] | None = None,
    *,
    allow_inline_secrets: bool = False,
    credentials_path: pathlib.Path | None = None,
) -> FederationConfig:
    """Load opt-in federation configuration from board-settings.json (or explicit dict) and runtime secrets.

    Inline private keys and gateway tokens in board-settings.json are ignored unless
    ``allow_inline_secrets=True``; production setups store them in ``data/runtime/federation-keys.json``.
    """
    cfg = raw if isinstance(raw, dict) else config.setting("federation", {})
    if not isinstance(cfg, dict):
        cfg = {}
    # The Settings sheet's switch ("mode": off | master | node) decides when it is set; without it the older
    # "enabled" and "role" keys (and their environment variables) still apply.
    mode = str(cfg.get("mode") or "").strip().lower()
    if mode == "off":
        return FederationConfig(enabled=False, role="standalone")
    if mode in ("master", "node"):
        role = mode
    else:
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

    rt_creds = load_runtime_credentials(credentials_path)
    raw_rt_peers = rt_creds.get("peers")
    rt_peers: dict[str, Any] = raw_rt_peers if isinstance(raw_rt_peers, dict) else {}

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
        if pid == board_id or not BOARD_ID_RE.match(pid):
            continue
        raw_pcreds = rt_peers.get(pid)
        pcreds: dict[str, Any] = raw_pcreds if isinstance(raw_pcreds, dict) else {}
        priv_key = str(pcreds.get("private_key_b64") or "").strip()
        if not priv_key and item.get("private_key_file"):
            priv_key = _read_runtime_key_file(str(item["private_key_file"]))
        if not priv_key and allow_inline_secrets:
            priv_key = str(item.get("private_key_b64") or "").strip()

        gw_tok = str(pcreds.get("gateway_token") or "").strip()
        if not gw_tok and allow_inline_secrets:
            gw_tok = str(item.get("gateway_token") or "").strip()

        peer_pub = str(item.get("peer_public_key_b64") or pcreds.get("peer_public_key_b64") or "").strip()
        # Fail closed: receipts must be Ed25519-verified unless the operator explicitly opts out.
        # Promote cogit_gateway automatically when gateway_url is configured without an explicit carrier.
        raw_carrier = str(item.get("carrier") or "").strip().lower()
        gateway_url = str(item.get("gateway_url") or "").strip()
        carrier = raw_carrier or ("cogit_gateway" if gateway_url else "direct")
        require_signed = item.get("require_signed_receipts", True) is not False
        # The gateway carrier cannot deliver without the peer key, so no opt-out applies to it.
        if (require_signed or carrier == "cogit_gateway") and not peer_pub:
            print(
                f"federation: peer {pid!r} rejected: peer_public_key_b64 is required "
                "(set require_signed_receipts: false to accept unsigned receipts)",
                flush=True,
            )
            continue
        peers_map[pid] = PeerTarget(
            board_id=pid,
            carrier=carrier,
            url=str(item.get("url") or "").strip(),
            key_id=str(item.get("key_id") or pcreds.get("key_id") or "").strip(),
            private_key_b64=priv_key,
            peer_public_key_b64=peer_pub,
            require_signed_receipts=require_signed,
            allow_insecure_http=bool(item.get("allow_insecure_http", False)),
            gateway_url=gateway_url,
            gateway_token=gw_tok,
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

    lease = MasterLease(str(cfg["lease_db"])) if cfg.get("lease_db") else None
    candidate = str(cfg.get("candidate_id") or board_id)
    if lease and role in ("master", "hybrid") and not cfg.get("candidate_id"):
        # Generated signing IDs include a suffix, so a board name alone cannot fence commands.
        key_ids = {peer.key_id for peer in peers_map.values()}
        if len(key_ids) != 1 or "" in key_ids:
            raise ValueError("HA master requires one shared outbound key_id across peers")
        candidate = key_ids.pop()
    urls = cfg.get("master_urls", [])
    if urls:
        if not lease or not isinstance(urls, list):
            raise ValueError("master_urls requires a list and lease_db")
        if any(not isinstance(entry, dict) or
               any(not isinstance(entry.get(k), str) or not entry[k].strip() for k in ("id", "url"))
               for entry in urls):
            raise ValueError("invalid master routes")
        routes = tuple((entry["id"].strip(), entry["url"].strip()) for entry in urls)
        if len(dict(routes)) != len(routes):
            raise ValueError("duplicate master route")
        master_id = str(cfg.get("master_peer_id", "master")).strip().lower()
        if master_id not in peers_map:
            raise ValueError("master_urls requires a configured master peer")
        peers_map[master_id] = replace(peers_map[master_id], master_urls=routes, lease=lease)
    if lease:
        for pid, peer in peers_map.items():
            if peer.carrier != "direct":
                raise ValueError("HA requires direct federation")
            if role in ("master", "hybrid"):
                if peer.key_id != candidate:
                    raise ValueError("candidate key_id must match candidate_id")
                peers_map[pid] = replace(peer, candidate=candidate, lease=lease)

    raw_keys = cfg.get("trusted_keys")
    trusted_keys_list: list[dict[str, Any]] = []
    if isinstance(raw_keys, list):
        for k in raw_keys:
            if isinstance(k, dict):
                entry = dict(k)
                entry["role"] = str(entry.get("role") or DEFAULT_ROLE).strip().lower()
                trusted_keys_list.append(entry)
    if lease:
        # a node fences commands to the lease owner's key; steer and cancel also check that the thread was placed by
        # the same principal (federation:<issuer_board>). Master candidates under different issuers would lose control
        # of every thread the other candidate placed after a failover, so they must share one logical issuer
        issuers = {str(e.get("issuer_board") or "").strip().lower() for e in trusted_keys_list if e["role"] == "master"}
        if len(issuers) > 1:
            raise ValueError("HA master candidate keys must share one issuer_board (the logical master name): got "
                             + ", ".join(sorted(issuers)))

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

    node_priv = str(rt_creds.get("node_private_key_b64") or "").strip()
    if not node_priv and cfg.get("node_private_key_file"):
        node_priv = _read_runtime_key_file(str(cfg["node_private_key_file"]))
    if not node_priv and allow_inline_secrets:
        node_priv = str(cfg.get("node_private_key_b64") or "").strip()

    gw_auth_tok = str(os.environ.get("BOARD_GATEWAY_AUTH_TOKEN") or rt_creds.get("gateway_auth_token") or "").strip()
    if not gw_auth_tok and allow_inline_secrets:
        gw_auth_tok = str(cfg.get("gateway_auth_token") or "").strip()

    return FederationConfig(
        enabled=True,
        lease=lease,
        candidate_id=candidate,
        role=role,
        board_id=board_id,
        remote_host=remote_host,
        remote_port=remote_port,
        node_private_key_b64=node_priv,
        gateway_auth_token=gw_auth_tok,
        max_concurrent_requests=max(1, int(cfg.get("max_concurrent_requests") or 32)),
        request_timeout_s=max(0.2, float(cfg.get("request_timeout_s") or 5.0)),
        poll_interval_s=max(0.2, float(cfg.get("poll_interval_s") or 5.0)),
        outbox_interval_s=max(0.1, float(cfg.get("outbox_interval_s") or 1.0)),
        base_backoff_s=max(0.05, float(cfg.get("base_backoff_s") or 1.0)),
        max_backoff_s=max(0.5, float(cfg.get("max_backoff_s") or 60.0)),
        default_ttl_s=max(1.0, float(cfg.get("default_ttl_s") or 3600.0)),
        peers=peers_map,
        trusted_keys=tuple(trusted_keys_list),
        quota_digest=quota_digest,
    )


# ---- Durable Outbox Delivery Worker -------------------------------------------------------------------------------

class OutboxWorker:
    """Master's persisted outbox delivery worker.

    Guarantees:
    - Strict FIFO ordering per target board (head-of-line item settles before later items for that board).
    - Zero head-of-line blocking across distinct target boards (independent per-target concurrency).
    - Exponential backoff on transient failures, optimistic expected_rev CAS, strict expires_at enforcement,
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
        exp: str | None
        ttl_for_hash: float | None = None
        if expires_at is not None:
            exp = parse_strict_utc(expires_at)
        else:
            effective_ttl = self.default_ttl_s if ttl_s is None else float(ttl_s)
            exp = _iso_utc(clock + timedelta(seconds=effective_ttl)) if effective_ttl > 0 else None
            ttl_for_hash = effective_ttl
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
            expires_at_from_ttl=ttl_for_hash,
            now=_iso_utc(clock),
        )

    def enqueue_rebalanced(
        self,
        thread_id: str,
        op: str,
        payload: dict[str, Any],
        *,
        quota_manager: QuotaDigestManager,
        mirror: FleetMirror | None = None,
        exclude: set[str] | tuple[str, ...] = (),
        expected_rev: int | None = None,
        request_id: str | None = None,
        ttl_s: float | None = None,
        expires_at: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Select a healthy VPS peer using fleet quota digests and enqueue the command (or raise DispatchThrottledError)."""
        decision = quota_manager.select_dispatch_target(self.peers, cloud_claude=_needs_claude(payload), mirror=mirror, exclude=exclude, now=now)
        chosen = decision.get("board_id")
        if decision.get("throttled") or not isinstance(chosen, str) or not chosen:
            raise DispatchThrottledError(decision)
        delivery = self.enqueue(
            chosen,
            thread_id,
            op,
            payload,
            expected_rev=expected_rev,
            request_id=request_id,
            ttl_s=ttl_s,
            expires_at=expires_at,
            now=now,
        )
        return {"board_id": chosen, "decision": decision, "delivery": delivery}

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

            if head["request_id"].startswith("fleet:") and not _signed_direct(peer):
                receipt = {"error": "signed direct peer required"}
                self.repository.complete_outbox(delivery_id, "rejected", receipt, increment_attempt=True, now=now_iso)
                return {"delivery_id": delivery_id, "target_board": target_board, "outcome": "rejected", "receipt": receipt}
            if peer.lease and peer.candidate:
                try:
                    owner, epoch = peer.lease.current()
                except sqlite3.Error:
                    owner = ""
                if owner != peer.candidate:
                    return {"delivery_id": delivery_id, "target_board": target_board, "outcome": "standby"}
                peer = replace(peer, epoch=epoch)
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
        """Deliver across all targets concurrently so one disconnected or slow VPS never stalls healthy peers."""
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

    def dispatch_ready(
        self,
        pool: ThreadPoolExecutor,
        inflight: dict[str, Future[list[dict[str, Any]]]],
        *,
        max_items_per_target: int = 16,
    ) -> list[str]:
        """Start a drain for every target that has none in flight, without waiting on any peer.

        Each target is scheduled independently: a stalled VPS keeps only its own drain busy,
        so items newly queued for healthy peers go out on the next tick instead of waiting
        for the slowest peer of the previous round.
        """
        for target_board, fut in list(inflight.items()):
            if fut.done():
                del inflight[target_board]
                exc = fut.exception()
                if exc is not None:
                    print(f"federation outbox {target_board}: {type(exc).__name__}: {exc}", flush=True)
        started: list[str] = []
        for target_board in self.repository.list_outbox_targets():
            if target_board in inflight:
                continue
            inflight[target_board] = pool.submit(self.drain_target, target_board, max_items=max_items_per_target)
            started.append(target_board)
        return started


# ---- Coalesced Changes Mirror & On-Demand History -----------------------------------------------------------------

class FleetMirror:
    """Master's hub-and-spoke remote_threads mirror backed by paginated peer coalesced changes feeds."""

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

    def sync_peer(self, board_id: str, *, limit: int = 200, max_pages: int = MAX_SYNC_PAGES) -> dict[str, Any]:
        """Paginate through all changes after the stored cursor without ever skipping unread pages."""
        peer = self.peers.get(board_id)
        if peer is None:
            raise KeyError(f"unknown peer board: {board_id}")
        after = self.repository.get_remote_cursor(board_id)
        total_fetched = 0
        total_upserted = 0
        total_deleted = 0
        total_quota = 0
        pages = 0
        cursor = after
        try:
            for _ in range(max(1, int(max_pages))):
                page = self.transport.pull_changes(peer, after_seq=cursor, limit=limit)
                pages += 1
                total_fetched += len(page.changes)
                page_max_seq = max((int(c.get("seq") or 0) for c in page.changes), default=cursor)
                # Advance to latest_seq ONLY when caught up (not has_more); otherwise advance only to the page's max seq.
                next_cursor = page_max_seq if page.has_more else max(page_max_seq, page.latest_seq)
                applied = self.repository.apply_remote_changes(board_id, page.changes, next_cursor)
                total_upserted += applied["upserted"]
                total_deleted += applied["deleted"]
                total_quota += applied["quota_updated"]
                cursor = applied["cursor"]
                if not page.has_more or not page.changes:
                    break
            self._record_health(board_id, ok=True, cursor=cursor)
            return {
                "ok": True,
                "board_id": board_id,
                "fetched": total_fetched,
                "pages": pages,
                "upserted": total_upserted,
                "deleted": total_deleted,
                "quota_updated": total_quota,
                "cursor": cursor,
            }
        except (TransportError, OSError, ValueError) as exc:
            health = self._record_health(board_id, ok=False, error=str(exc), cursor=cursor)
            return {
                "ok": False,
                "board_id": board_id,
                "error": str(exc),
                "cursor": cursor,
                "consecutive_errors": health["consecutive_errors"],
            }

    def sync_all(self, *, max_workers: int = 8, limit: int = 200) -> dict[str, dict[str, Any]]:
        """Poll every configured peer concurrently; one disconnected or slow VPS never stalls healthy peers."""
        if not self.peers:
            return {}
        workers = max(1, min(int(max_workers), len(self.peers)))
        results: dict[str, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {bid: pool.submit(self.sync_peer, bid, limit=limit) for bid in sorted(self.peers)}
            for bid, fut in futures.items():
                results[bid] = fut.result()
        return results

    def fetch_thread_history(
        self, board_id: str, thread_id: str, *, limit: int = 100, before: int | None = None,
    ) -> dict[str, Any]:
        """Fetch one page of a remote thread's history on demand, only when it is opened.

        Pages run newest to oldest: pass the returned ``next_before`` as ``before`` to read
        the next older page while ``has_more`` is true.
        """
        peer = self.peers.get(board_id)
        if peer is None:
            raise KeyError(f"unknown peer board: {board_id}")
        return self.transport.fetch_thread_messages(peer, thread_id, limit=limit, before=before)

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

def _needs_claude(payload: dict[str, Any]) -> bool:
    return bool(payload.get("cloud")) and (payload.get("cloudProvider") or payload.get("engine") or CLAUDE) == CLAUDE


def _probe_failed(digest: dict[str, Any]) -> bool:
    probe = digest.get("cloud_claude")
    return isinstance(probe, dict) and probe.get("healthy") is False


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
        """Build a compact 1-minute spend/quota roll-up digest directly from live SQLite tables or provided state."""
        clock = time.time() if now is None else float(now)
        snap = state if isinstance(state, dict) else self.repository.read_live_quota_snapshot()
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
            eng = str(t.get("engine") or CLAUDE)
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
        from . import cloudhelper
        digest["cloud_claude"] = cloudhelper.health()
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
        cloud_claude: bool = False,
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
                eval_entry = {"board_id": bid, "eligible": True, "throttle_state": "green", "quota_pressure": 0.0, "active_runs": 0}
                evaluations.append(eval_entry)
                scored.append((0, 0.0, 0, bid, eval_entry))
                continue

            if cloud_claude and _probe_failed(digest):
                evaluations.append({"board_id": bid, "eligible": False, "reason": "cloud_claude_unavailable"})
                continue

            gen_dt = _parse_utc(str(digest.get("generated_at") or ""))
            if gen_dt is None or (clock - gen_dt).total_seconds() > self.quota_cfg.stale_after_s:
                # A digest with no readable timestamp has no known age: treat it as stale, never as fresh.
                evaluations.append({"board_id": bid, "eligible": False, "reason": "stale_quota_digest"})
                continue

            try:
                state = str(digest.get("throttle_state") or "green").lower()
                pressure = float(digest.get("quota_pressure") or 0.0)
                active = int(digest.get("active_runs") or 0)
                raw_cap = digest.get("capacity_available")
                cap = int(raw_cap) if raw_cap is not None else max(0, peer.max_inflight_threads - active)
                spend_1h = float(digest.get("spend_1h_usd") or 0.0)
            except (TypeError, ValueError, OverflowError):
                # A peer's malformed digest must not crash dispatch to its healthy siblings.
                evaluations.append({"board_id": bid, "eligible": False, "reason": "invalid_quota_digest"})
                continue
            raw_accepting = digest.get("accepting_dispatches", True)
            accepting = raw_accepting.strip().lower() not in ("false", "0", "no", "") if isinstance(raw_accepting, str) \
                else bool(raw_accepting)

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


# ---- Live Board State Reconciliation & Runtime Coordinator --------------------------------------------------------

def reconcile_live_mutation(mutation: dict[str, Any]) -> None:
    """Reconcile a committed remote federation write into live store.state so snapshot saves never clobber it."""
    tid = str(mutation.get("thread_id") or "")
    if not tid:
        return
    if mutation.get("op") == "thread.cancel":
        from . import threadcontrol
        with store.lock:
            current = store.state["threads"].get(tid) or {}
            if not current.get("cloud") or current.get("createdByFederation") != mutation["principal"]:
                raise PlacementError("thread is no longer controlled by this peer")
        threadcontrol.stop_one(tid, "cancelled by placing board", mutation["principal"], force=True)
        store.save_and_push()
        return
    fresh: dict[str, Any] | None = None
    with store.lock:
        threads_map = store.state.setdefault("threads", {})
        messages_list = store.state.setdefault("messages", [])
        if mutation.get("deleted"):
            threads_map.pop(tid, None)
        elif isinstance(mutation.get("thread"), dict):
            if mutation.get("op") != "thread.steer" or tid not in threads_map:
                threads_map[tid] = dict(mutation["thread"])
        raw_msg = mutation.get("message")
        if isinstance(raw_msg, dict) and raw_msg.get("id"):
            mid = str(raw_msg["id"])
            if not any(isinstance(m, dict) and str(m.get("id") or "") == mid for m in messages_list):
                messages_list.append(dict(raw_msg))
                fresh = messages_list[-1]
            else:
                fresh = None
    if fresh is not None:
        # a message from another board only queues here: it starts no local run without the owner's click
        if fresh.get("federationHeld"):
            federation_guard.log_held(tid, fresh)
        else:
            if not federation_guard.hold(tid, fresh) and mutation.get("op") == "thread.steer":
                from . import steer
                with store.lock:
                    current = threads_map.get(tid) or {}
                    if current.get("cloud") and fresh.get("state") == "queued":
                        try:
                            steer.send_now(tid, current, fresh)
                        except OSError:
                            fresh["state"] = "queued"
    store.save_and_push()


def live_thread_defaults() -> dict[str, Any]:
    """What a thread another board makes here gets from this board: this board drives it, in its own default folder
    (another board's paths mean nothing here), so its run can start: in the cloud, or here after the owner's click."""
    from . import threads as board_threads            # orchestration peer, imported late
    return {"cwd": board_threads.default_folder(), "driver": "board", "run": "idle"}


class FederationRuntime:
    """Manages optional background loops, remote listener, and live state sync when federation is enabled."""

    def __init__(
        self,
        cfg: FederationConfig,
        repository: SqliteBoardStore,
        *,
        transport: RemoteTransport | None = None,
        reconcile_live_state: bool = True,
    ) -> None:
        self.cfg = cfg
        self.repository = repository
        self.reconcile_live_state = bool(reconcile_live_state)
        self.keys = FederationKeyStore(repository)
        self.keys.sync_trusted_keys(cfg.trusted_keys)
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

    def dispatch_rebalanced(
        self,
        thread_id: str,
        op: str,
        payload: dict[str, Any],
        *,
        exclude: set[str] | tuple[str, ...] = (),
        expected_rev: int | None = None,
        request_id: str | None = None,
        ttl_s: float | None = None,
        expires_at: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Quota-aware dispatch: select a non-throttled peer via QuotaDigestManager and enqueue in outbox."""
        return self.outbox.enqueue_rebalanced(
            thread_id,
            op,
            payload,
            quota_manager=self.quota,
            mirror=self.mirror,
            exclude=exclude,
            expected_rev=expected_rev,
            request_id=request_id,
            ttl_s=ttl_s,
            expires_at=expires_at,
            now=now,
        )

    def _on_snapshot(self, repo: SqliteBoardStore, snap: dict[str, Any], previous: dict[str, Any] | None) -> None:
        if not self.cfg.emits_changes:
            return
        try:
            repo.sync_changes_from_state(snap, previous, self.cfg.board_id)
        except Exception as exc:
            print(f"federation changes hook: {type(exc).__name__}: {exc}", flush=True)

    def _seed_initial_changes(self) -> None:
        """A board that already has threads but never emitted a change gets them seeded once, so the master's first
        mirror pull sees them instead of waiting for each thread to be touched."""
        if not (self.cfg.emits_changes and self.reconcile_live_state):
            return
        try:
            if self.repository.latest_change_seq() != 0:
                return
            with store.lock:
                snap = json.loads(json.dumps(store.state, default=str)) if store.state.get("threads") else None
            if snap is None:
                snap = self.repository.read_state()
            if isinstance(snap, dict) and snap.get("threads"):
                self.repository.sync_changes_from_state(snap, None, self.cfg.board_id)
        except Exception as exc:
            print(f"federation initial changes: {type(exc).__name__}: {exc}", flush=True)

    def start(self) -> None:
        if not self.cfg.enabled:
            return
        self._stop.clear()
        if self.cfg.emits_changes:
            self._commit_hook = self._on_snapshot
            store.register_commit_hook(self._commit_hook)
            self._seed_initial_changes()
        if self.cfg.serves_remote:
            from . import federation_http
            self._http_server = federation_http.start_server(
                self.cfg.remote_host,
                self.cfg.remote_port,
                board_id=self.cfg.board_id,
                repository=self.repository,
                key_store=self.keys,
                lease=self.cfg.lease,
                quota_manager=self.quota if self.cfg.quota_digest.enabled else None,
                node_private_key_b64=self.cfg.node_private_key_b64,
                gateway_auth_token=self.cfg.gateway_auth_token,
                max_concurrent=self.cfg.max_concurrent_requests,
                request_timeout_s=self.cfg.request_timeout_s,
                mutation_hook=reconcile_live_mutation if self.reconcile_live_state else None,
                thread_defaults=live_thread_defaults if self.reconcile_live_state else None,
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
        inflight: dict[str, Future[list[dict[str, Any]]]] = {}
        pool = ThreadPoolExecutor(max_workers=max(8, len(self.cfg.peers)), thread_name_prefix="federation-outbox")
        try:
            while not self._stop.is_set():
                try:
                    lease = self.cfg.lease
                    if not lease or lease.current(self.cfg.candidate_id)[0] == self.cfg.candidate_id:
                        self.outbox.dispatch_ready(pool, inflight)
                except Exception as exc:
                    print(f"federation outbox loop: {type(exc).__name__}: {exc}", flush=True)
                self._stop.wait(min(1.0, self.cfg.outbox_interval_s) if self.cfg.lease else self.cfg.outbox_interval_s)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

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
        try:
            rt.start()
        except Exception:
            rt.stop()
            raise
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


def restart() -> FederationRuntime | None:
    """Apply a changed switch in Settings at once: stop what runs, then start what the settings now say."""
    stop_active()
    return start_if_enabled()


# ---- The master's page: its nodes' threads (read only) and placing a new thread on a node -------------------------

class PlacementError(RuntimeError):
    """Why a thread can't be placed on another board (federation off, not the master, an unknown node)."""


def _age_s(stamp: Any, now: datetime) -> float | None:
    parsed = _parse_utc(stamp if isinstance(stamp, str) else None)
    return None if parsed is None else max(0.0, round((now - parsed).total_seconds(), 1))


def _local_fleet_counts(rt: FederationRuntime) -> dict[str, Any]:
    """This board's own non-ORCH threads, counted from its live store (falling back to the repository's live tables)."""
    snap: dict[str, Any] | None = None
    try:
        snap = rt.repository.read_live_quota_snapshot()
    except Exception:
        snap = None
    if not isinstance(snap, dict) or not isinstance(snap.get("threads"), dict):
        with store.lock:
            snap = {"threads": dict(store.state.get("threads") or {}), "messages": list(store.state.get("messages") or []),
                    "permissions": list(store.state.get("permissions") or [])}
    counts = {"threads": 0, "working": 0, "need": 0, "done": 0, "waiting_cards": 0, "spend_usd": 0.0}
    live: set[str] = set()
    for tid, t in (snap.get("threads") or {}).items():
        if str(tid).upper() == "ORCH" or not isinstance(t, dict):
            continue
        live.add(str(tid))
        counts["threads"] += 1
        st = str(t.get("status") or "").lower()
        if st == "done":
            counts["done"] += 1
        elif t.get("run") == "running" or st in ("working", "running"):
            counts["working"] += 1
        elif st in ("need", "needs", "open"):
            counts["need"] += 1
    for p in snap.get("permissions") or []:
        if isinstance(p, dict) and str(p.get("thread") or "") in live and p.get("state") in ("pending", "waiting"):
            counts["waiting_cards"] += 1
    spend = 0.0
    for m in snap.get("messages") or []:
        if not isinstance(m, dict) or m.get("state") == "deleted" or str(m.get("thread") or "") not in live:
            continue
        for key in ("spend_usd", "cost_usd", "cost"):
            val = m.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                spend += float(val)
                break
    counts["spend_usd"] = round(spend, 6)
    return counts


def fleet_view(*, now: datetime | None = None) -> dict[str, Any]:
    """What a master shows of its nodes, read from its own mirror only (no call to a node): this board first (self), then
    each node with the age of its last good mirror pull, and each node's threads tagged with the board they run on.
    Empty unless this board's switch in Settings says master."""
    rt = active_runtime()
    if rt is None or not rt.cfg.runs_master:
        return {"role": rt.cfg.role if rt is not None else "off", "nodes": [], "threads": []}
    clock = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    local = _local_fleet_counts(rt)
    try:
        local_digest = rt.quota.latest_local_digest()
    except Exception:
        local_digest = None
    me: dict[str, Any] = {"board": rt.cfg.board_id, "self": True, "role": rt.cfg.role, "carrier": "local",
                          "healthy": True, "mirrored_at": _iso_utc(clock), "mirror_age_s": 0.0, "error": "",
                          **local, "quota": local_digest}
    summary = rt.mirror.fleet_summary()
    per_board = {str(b.get("board_id")): b for b in summary.get("boards", [])}
    digests = rt.quota.fleet_quota_digests()
    nodes: dict[str, dict[str, Any]] = {}
    for bid in sorted(rt.cfg.peers):
        health = rt.mirror.peer_health(bid)
        last_ok = str(health.get("last_ok_at") or "")
        b = per_board.get(bid, {})
        nodes[bid] = {"board": bid, "self": False, "carrier": rt.cfg.peers[bid].carrier,
                      "healthy": bool(health.get("healthy", True)) and bool(last_ok),
                      "mirrored_at": last_ok, "mirror_age_s": _age_s(last_ok, clock),
                      "error": str(health.get("last_error") or "")[:200],
                      "threads": int(b.get("threads") or 0), "working": int(b.get("working") or 0),
                      "need": int(b.get("need") or 0), "done": int(b.get("done") or 0),
                      "waiting_cards": int(b.get("waiting_cards") or 0),
                      "spend_usd": float(b.get("spend_usd") or 0.0), "quota": digests.get(bid)}
    rows = []
    for r in rt.repository.list_remote_threads():
        node = nodes.get(r["board_id"])
        if node is None or r["thread_id"].upper() == "ORCH":
            continue                                  # a board no longer configured, or a node's own orchestrator
        rows.append({"board": r["board_id"], "thread": r["thread_id"], "title": r["title"], "status": r["status"],
                     "run": r["summary"].get("run", "idle"), "pr": r["summary"].get("pr"),
                     "queued": bool(r["summary"].get("queued")),
                     "stopped": bool(r["summary"].get("stopped")), "rev": r["rev"],
                     "needs": r["needs"], "waiting_cards": r["waiting_cards"], "updated_at": r["updated_at"],
                     "mirrored_at": node["mirrored_at"], "mirror_age_s": node["mirror_age_s"]})
    allnodes = [me, *nodes.values()]
    healthy = sum(1 for n in allnodes if n["healthy"])

    def _sum(key: str) -> Any:
        return sum(n[key] for n in allnodes)
    return {"role": rt.cfg.role, "board": rt.cfg.board_id, "nodes": allnodes, "threads": rows,
            "summary": {"boards_total": len(allnodes), "boards_healthy": healthy,
                        "boards_unreachable": len(allnodes) - healthy, "threads_total": _sum("threads"),
                        "working_total": _sum("working"), "need_total": _sum("need"), "done_total": _sum("done"),
                        "waiting_cards_total": _sum("waiting_cards"), "spend_usd_total": round(_sum("spend_usd"), 6)}}


def place_on_node(node: str, title: str, text: str, *, engine: str = "") -> dict[str, Any]:
    """Make a thread on one of the master's nodes and hand it its first message, through the outbox.

    The thread runs in that board's cloud (thread.create carries cloud: true), and the node's own guard still holds
    any local run for its owner's click. Delivery is tried at once; a node that can't be reached gets the commands
    from the outbox loop later. Raises PlacementError when this board is not a master or the node is unknown."""
    rt = active_runtime()
    if rt is None or not rt.cfg.runs_master:
        raise PlacementError("federation is off on this board: set it to master in Settings first")
    node = str(node or "").strip().lower()
    if node not in rt.cfg.peers:
        raise PlacementError(f"{node or 'no board'} is not one of this board's nodes")
    text = str(text or "").strip()
    if not text:
        raise PlacementError("the thread needs a first message")
    tid = f"{rt.cfg.board_id[:40]}-{uuid.uuid4().hex[:8]}"   # its name says which board placed it
    payload: dict[str, Any] = {"title": " ".join(str(title or "").split())[:200], "cloud": True}
    if engine:
        payload["engine"] = engine
    if _needs_claude(payload) and _probe_failed(rt.quota.fleet_quota_digests().get(node, {})):
        raise PlacementError("Cloud Claude unavailable: check fleet health and refresh OAuth or update the CLI")
    made = rt.outbox.enqueue(node, tid, "thread.create", payload, expected_rev=0, request_id=f"place-{tid}")
    sent = rt.outbox.enqueue(node, tid, "thread.send", {"text": text}, expected_rev=1, request_id=f"place-{tid}-first")
    rt.outbox.drain_target(node)
    outcomes = [str((rt.repository.get_outbox_item(d["delivery_id"]) or {}).get("outcome") or "pending")
                for d in (made, sent)]
    mirrored = bool(rt.mirror.sync_peer(node).get("ok")) if outcomes == ["acked", "acked"] else False
    return {"thread": tid, "board": node, "delivered": outcomes == ["acked", "acked"], "outcomes": outcomes,
            "mirrored": mirrored}


def _signed_direct(peer: PeerTarget) -> bool:
    if peer.carrier != "direct" or not (peer.key_id and peer.private_key_b64 and peer.peer_public_key_b64):
        return False
    try:
        url = urlsplit(peer.url)
        host = url.hostname or ""
        if url.scheme not in ("http", "https") or url.username is not None:
            return False
        if host == "localhost":
            return True
        if host.endswith(".ts.net"):
            return _own_tailnet_name(host)
        return _tailnet_ip(ipaddress.ip_address(host))
    except ValueError:
        return False


def _tailnet_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_loopback or ip in tailnet.TAILNET_V4 or ip in tailnet.TAILNET_V6


def _own_tailnet_name(host: str) -> bool:
    """A *.ts.net name is a tailnet peer only in this board's own tailnet: every tailnet's Funnel hosts are public
    *.ts.net names too. With BOARD_TAILNET_HOST set, the name must share its tailnet suffix (tailXXXX.ts.net);
    without it, every address the name resolves to must be a tailnet address (MagicDNS answers those only inside the
    tailnet). A name that does not resolve is not trusted."""
    own = tailnet.host()
    if own.endswith(".ts.net") and "." in own:
        suffix = own.split(".", 1)[1]
        return suffix.count(".") >= 2 and host.endswith("." + suffix)
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False
    addrs = {ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]) for info in infos}
    return bool(addrs) and all(_tailnet_ip(a) for a in addrs)


_dispatch_lock = threading.Lock()


def queue_remote(op: str, request_id: str, node: str, tid: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Only local database work here. The runtime delivers in peer order and polls changes independently."""
    rt = active_runtime()
    if not rt or not rt.cfg.runs_master:
        raise PlacementError("master mode required")
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", request_id):
        raise ValueError("a stable request_id is required")
    rid = "fleet:" + request_id
    if op == "thread.dispatch":
        tid = rt.cfg.board_id[:24] + "-" + uuid.uuid5(uuid.NAMESPACE_URL, rt.cfg.board_id + "/" + rid).hex
    elif not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}", tid) or tid == "ORCH":
        raise ValueError("invalid remote thread")
    with _dispatch_lock:
        peers = {k: v for k, v in rt.cfg.peers.items() if _signed_direct(v)}
        previous = rt.repository.federation_target(rid)
        needs_claude = op == "thread.dispatch" and _needs_claude({**payload, "cloud": True})
        if node in ("", "auto") and op == "thread.dispatch":
            node = previous
            if not node:
                load = rt.repository.federation_load()
                eligible = {k: v for k, v in peers.items() if load.get(k, 0) < v.max_inflight_threads
                            and rt.mirror.peer_health(k).get("last_ok_at")}
                decision = rt.quota.select_dispatch_target(eligible, cloud_claude=needs_claude, mirror=rt.mirror)
                candidates = [c for c in decision["candidates"] if c["eligible"]]
                if not candidates:
                    raise PlacementError("no healthy peer with capacity")
                node = min(candidates, key=lambda c: (c["throttle_state"] != "green", c["quota_pressure"],
                           max(c["active_runs"], load.get(c["board_id"], 0)), c["board_id"]))["board_id"]
        elif needs_claude and not previous and _probe_failed(rt.quota.fleet_quota_digests().get(node, {})):
            raise PlacementError("Cloud Claude unavailable: check fleet health and refresh OAuth or update the CLI")
        if node not in peers:
            raise PlacementError("a configured signed direct tailnet peer is required")
        try:
            item = rt.outbox.enqueue(node, tid, op, payload, request_id=rid,
                                     expected_rev=0 if op == "thread.dispatch" else None)
        except IdempotencyConflict as exc:
            raise PlacementError("request_id already used for a different command") from exc
    return {"board": node, "thread": tid, "request_id": request_id, "outcome": item["outcome"],
            "delivery_id": item["delivery_id"]}

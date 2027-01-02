"""Dedicated opt-in HTTP listener for /remote/v1/* federation endpoints.

Bound only when federation is explicitly enabled with a non-zero remote_port. Never serves the
browser UI, never accepts browser cookies, blocks local Board agent subprocesses, bounds
concurrency and socket read timeouts, enforces per-operation least-privilege authorization,
binds gateway operations to Ed25519 signatures, signs receipts with the node's Ed25519 key,
and reconciles committed remote writes into live Board state.
"""
from __future__ import annotations

from collections.abc import Callable
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import sqlite3
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .federation_transport import MasterLease
from . import (
    agents,
    cleanup,
    config,
    db,
    fence,
    intake,
    mobile_auth,
    payload,
    peers,
    permissions,
    scorecard,
    statscache,
    stats,
    status,
    store,
    super_agent,
    threadcontrol,
    threads,
    usage,
)
from .engines.caps import CODEX, FIXTURE
from .federation import QuotaDigestManager
from . import federation_hpke as hpke
from .federation_crypto import (
    HEADER,
    FederationKeyStore,
    ReplayCache,
    sign_receipt,
    verify_envelope,
    verify_request,
)

MAX_REMOTE_BODY = 1024 * 1024  # 1 MiB
MAX_SEQ = 2**63 - 1  # SQLite INTEGER range
MAX_PAGE = 500


def _int_param(value: Any, *, default: int, lo: int, hi: int, clamp: bool = False, query: bool = False) -> int:
    """Strictly parse a paging parameter: a JSON integer, or a plain decimal string from a query.

    Booleans, floats, lists, signs and out-of-range values raise ValueError (-> 400) so a
    malformed request can never reach SQLite or be silently treated as the default.
    """
    if value is None:
        return default
    if isinstance(value, str) and query:
        if not value.isascii() or not value.isdigit() or len(value) > 19:
            raise ValueError("not a non-negative integer")
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("not an integer")
    if value > hi and clamp:
        return hi
    if not lo <= value <= hi:
        raise ValueError("out of range")
    return value


def _opt_int_param(value: Any, *, lo: int, hi: int, query: bool = False) -> int | None:
    return None if value is None else _int_param(value, default=lo, lo=lo, hi=hi, query=query)


def _query_param(qs: dict[str, list[str]], name: str) -> str | None:
    vals = qs.get(name)
    if not vals:
        return None
    if len(vals) != 1:
        raise ValueError(f"repeated {name}")
    return vals[0]
READ_ROLES = frozenset({"peer", "manager", "master", "owner"})
CONTROL_ROLES = frozenset({"manager", "master", "owner"})
PERMISSION_DECIDE_ROLES = frozenset({"owner"})
VALID_TABS = frozenset({"need", "working", "waiting", "paused", "done", "all"})
VALID_STATS_PERIODS = frozenset({"day", "week", "month"})
GATEWAY_OPERATIONS = (
    "board.command.thread.create",
    "board.command.thread.dispatch",
    "board.command.thread.update",
    "board.command.thread.status",
    "board.command.thread.send",
    "board.command.thread.delete",
    "board.command.command.noop",
    "board.changes.pull",
    "board.thread.messages",
    "board.quota.digest",
    "board.state.snapshot",
    "board.folders.list",
    "board.engines.list",
    "board.permission.decide",
    "board.thread.stop",
    "board.super.feed",
    "board.stats.summary",
)
OP_ROLES: dict[str, frozenset[str]] = {
    "command.noop": CONTROL_ROLES,
    "thread.create": CONTROL_ROLES,
    "thread.dispatch": frozenset({"master", "owner"}),
    "thread.steer": frozenset({"master", "owner"}),
    "thread.cancel": frozenset({"master", "owner"}),
    "thread.update": CONTROL_ROLES,
    "thread.status": CONTROL_ROLES,
    "thread.send": CONTROL_ROLES,
    "thread.delete": frozenset({"owner"}),
}


def _sanitize_remote_value(value: Any, marker: str) -> Any:
    """Recursively strip forged prompt-fence lookalikes from untrusted remote strings, dicts, and lists."""
    if isinstance(value, str):
        return fence.clean(value, marker)
    if isinstance(value, dict):
        return {k: _sanitize_remote_value(v, marker) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_remote_value(v, marker) for v in value]
    return value


def _sanitize_remote_payload(payload: dict[str, Any]) -> dict[str, Any]:
    marker = fence.new_marker()
    out = _sanitize_remote_value(payload, marker)
    return out if isinstance(out, dict) else {}


class RemoteFederationServer(ThreadingHTTPServer):
    """Dedicated ThreadingHTTPServer serving /remote/v1/* with bounded concurrency and read timeouts."""

    daemon_threads = True
    allow_reuse_address = sys.platform != "win32"

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        board_id: str,
        repository: db.SqliteBoardStore,
        key_store: FederationKeyStore,
        lease: MasterLease | None = None,
        quota_manager: QuotaDigestManager | None = None,
        hpke_private_key: str = "",
        node_private_key_b64: str = "",
        gateway_auth_token: str = "",
        gateway_recipient_id: str = "",
        max_concurrent: int = 32,
        request_timeout_s: float = 5.0,
        enforce_start_time: bool = True,
        mutation_hook: Callable[[dict[str, Any]], None] | None = None,
        thread_defaults: Callable[[], dict[str, Any]] | None = None,
        post_commit_hook: Callable[[RemoteFederationHandler, dict[str, Any], bool], None] | None = None,
        metrics_provider: Callable[[float, float], dict[str, Any]] | None = None,
    ) -> None:
        self.board_id = board_id
        self.metrics_provider = metrics_provider
        self.lease = lease
        self.repository = repository
        self.key_store = key_store
        self.quota_manager = quota_manager
        self.hpke_private_key = hpke_private_key
        self.node_private_key_b64 = node_private_key_b64
        self.gateway_auth_token = gateway_auth_token
        self.expected_recipient_id = gateway_recipient_id or f"board:{board_id}"
        self.max_concurrent = max(1, int(max_concurrent))
        self.request_timeout_s = max(0.2, float(request_timeout_s))
        self._conn_slots = threading.BoundedSemaphore(self.max_concurrent)
        self.replay_cache = ReplayCache(repository)
        self.started_at = time.time() if enforce_start_time else None
        self.mutation_hook = mutation_hook
        self.cancel_lock = threading.Lock()
        self.thread_defaults = thread_defaults
        self.post_commit_hook = post_commit_hook
        super().__init__(server_address, RemoteFederationHandler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._conn_slots.acquire(blocking=False):
            try:
                body = b'{"error":"server_busy"}'
                resp = (
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Connection: close\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    + body
                )
                request.sendall(resp)
                try:
                    request.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                # Drain unread client bytes before closing: on Windows, closing a socket with
                # unread request data emits a TCP RST (WinError 10053) before the client reads 503.
                try:
                    request.settimeout(0.05)
                    for _ in range(4):
                        if not request.recv(4096):
                            break
                except OSError:
                    pass
            except OSError:
                pass
            finally:
                self.close_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_slots.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        if isinstance(sys.exc_info()[1], (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class RemoteFederationHandler(BaseHTTPRequestHandler):
    """HTTP handler restricted exclusively to /remote/v1/* federation routes."""

    server: RemoteFederationServer  # type: ignore[assignment]

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.settimeout(self.server.request_timeout_s)
        except OSError:
            pass

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _sign_if_configured(self, body: dict[str, Any]) -> dict[str, Any]:
        if self.server.node_private_key_b64 and "receipt_signature" not in body:
            signed = dict(body)
            signed["receipt_signature"] = sign_receipt(self.server.node_private_key_b64, self.server.board_id, signed)
            return signed
        return body

    def _send_json(self, status: int, body: dict[str, Any], *, sign: bool = False) -> None:
        out = self._sign_if_configured(body) if (sign and status == 200) else body
        if sign and urlsplit(self.path).path != "/remote/v1/health":
            try:
                out = hpke.seal(self._reply_pin, out, "direct:" + self.headers[HEADER])
            except ValueError:
                status, out = 400, {"error": "invalid reply key"}
        raw = json.dumps(out, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _refuse_local_agent(self) -> bool:
        """Refuse callers from Board agent subprocesses on loopback connections."""
        client = getattr(self, "client_address", None)
        addr = getattr(self.server, "server_address", None)
        if not isinstance(client, tuple) or not isinstance(addr, tuple):
            return False
        if not mobile_auth.is_loopback(client):
            return False
        with store.lock:
            roots = peers.run_roots(store.state, store.procs)
            ipid = intake.pid()
            if ipid:
                roots[ipid] = intake.LANE
        caller = peers.agent_of(int(client[1]), int(addr[1]), roots)
        if caller not in ("", None):
            self._send_json(403, {"error": "board agent runs may not call federation endpoints"})
            return True
        return False

    def _read_body(self) -> bytes | None:
        if self.headers.get("Transfer-Encoding"):
            self._send_json(400, {"error": "chunked transfer encoding not supported"})
            return None
        raw_len = self.headers.get("Content-Length", "0").strip()
        if not raw_len.isdigit():
            self._send_json(400, {"error": "invalid content-length"})
            return None
        size = int(raw_len)
        if size > MAX_REMOTE_BODY:
            self._send_json(413, {"error": "request body too large"})
            return None
        if size == 0:
            return b""
        try:
            data = self.rfile.read(size)
        except (TimeoutError, OSError):
            self.close_connection = True
            self._send_json(408, {"error": "request read timeout"})
            return None
        if len(data) != size:
            self._send_json(400, {"error": "incomplete request body"})
            return None
        return data

    def _auth_direct(self, method: str, body: bytes, allowed_roles: frozenset[str]) -> tuple[Any, bool]:
        if self._refuse_local_agent():
            return None, False
        sig = str(self.headers.get(HEADER) or "")
        if not sig:
            self._send_json(401, {"error": "missing federation signature"})
            return None, False
        key, err = verify_request(
            sig,
            self.server.board_id,
            method,
            self.path,
            body,
            self.server.key_store.resolve,
            replay_cache=self.server.replay_cache,
            min_ts=self.server.started_at,
        )
        if key is None:
            self._send_json(401, {"error": err})
            return None, False
        if key.role not in allowed_roles:
            self._send_json(403, {"error": f"role {key.role!r} is not permitted for this route"})
            return None, False
        return key, True

    def _execute_command(self, key: Any, cmd: dict[str, Any]) -> tuple[int, dict[str, Any], bool]:
        op = str(cmd.get("op") or "").strip()
        thread_id = str(cmd.get("thread_id") or "").strip()
        request_id = str(cmd.get("request_id") or "").strip()
        if not op or not thread_id or not request_id:
            return 400, {"error": "op, thread_id, and request_id are required"}, False
        allowed_for_op = OP_ROLES.get(op)
        if allowed_for_op is None:
            return 400, {"error": f"unsupported remote operation: {op}"}, False
        if key.role not in allowed_for_op:
            return 403, {"error": f"role {key.role!r} is not permitted for operation {op!r}"}, False

        if self.server.lease:
            try:
                owner, epoch = self.server.lease.current()
            except sqlite3.Error:
                return 503, {"error": "lease unavailable"}, False
            if not owner or key.key_id != owner or cmd.get("leader_epoch") != epoch:
                return 503, {"error": "stale leader"}, False

        if op == "thread.cancel":
            if self.server.mutation_hook is None:
                return 503, {"error": "live control unavailable"}, False
            if not self.server.cancel_lock.acquire(blocking=False):
                return 503, {"error": "stop in progress"}, False
            try:
                return self._apply_command(key, cmd, op, thread_id, request_id)
            finally:
                self.server.cancel_lock.release()
        return self._apply_command(key, cmd, op, thread_id, request_id)

    def _apply_command(self, key: Any, cmd: dict[str, Any], op: str, thread_id: str,
                       request_id: str) -> tuple[int, dict[str, Any], bool]:
        expected_rev_raw = cmd.get("expected_rev")
        expected_rev: int | None
        if expected_rev_raw is None:
            expected_rev = None
        elif isinstance(expected_rev_raw, int) and not isinstance(expected_rev_raw, bool):
            expected_rev = expected_rev_raw
        else:
            return 400, {"error": "expected_rev must be an integer or null"}, False

        expires_at = cmd.get("expires_at")
        if expires_at is not None:
            try:
                expires_at = db.parse_strict_utc(expires_at)
            except ValueError as exc:
                return 400, {"error": str(exc)}, False

        payload = cmd.get("payload")
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            return 400, {"error": "payload must be an object"}, False

        clean_payload = _sanitize_remote_payload(payload)
        canonical_envelope = {
            "op": op,
            "thread_id": thread_id,
            "payload": clean_payload,
        }
        try:
            receipt, replayed, mutation = self.server.repository.apply_remote_command_ex(
                board_id=self.server.board_id,
                scope=thread_id,
                principal_id=key.principal.id,
                op=op,
                request_id=request_id,
                envelope=canonical_envelope,
                expected_rev=expected_rev,
                expires_at=expires_at,
                create_defaults=(self.server.thread_defaults()
                                 if op in ("thread.create", "thread.dispatch") and self.server.thread_defaults is not None else None),
            )
        except db.RevisionConflict as exc:
            return 409, {
                "error": exc.code,
                "thread_id": thread_id,
                "expected_rev": exc.expected_rev,
                "actual_rev": exc.actual_rev,
            }, False
        except db.IdempotencyConflict as exc:
            return 409, {"error": exc.code, "request_id": request_id}, False
        except PermissionError as exc:
            if op == "thread.send" and thread_id == "ORCH":
                store.log_decision({"thread": "ORCH", "decision": "federation-send-refused", "source": "rule",
                                    "principal": key.principal.id,
                                    "reason": "a message from another board never reaches the orchestrator"})
            return 403, {"error": str(exc)}, False
        except TimeoutError:
            return 410, {"error": "expired", "request_id": request_id}, False
        except KeyError as exc:
            return 404, {"error": str(exc)}, False
        except ValueError as exc:
            return 400, {"error": str(exc)}, False
        except db.CapacityError as exc:
            return exc.status, {"error": exc.code}, False
        except OSError as exc:
            return 503, {"error": f"storage_unavailable: {exc}"}, False

        if not replayed and mutation is not None and self.server.mutation_hook is not None:
            try:
                self.server.mutation_hook(mutation)
                if op == "thread.cancel":
                    self.server.repository.settle_remote_cancel(thread_id, key.principal.id, request_id)
            except Exception as exc:
                if op == "thread.cancel":
                    return 503, {"error": "stop not confirmed"}, False
                print(f"federation live state reconciliation: {type(exc).__name__}: {exc}", flush=True)

        return 200, {**receipt, "replayed": replayed}, replayed

    def _thread_page(self, tid: str, found: tuple[dict[str, Any], int], limit: int, before: int | None) -> dict[str, Any]:
        body, rev = found
        messages, next_before = self.server.repository.read_thread_messages_page(tid, limit=limit, before_seq=before)
        return {
            "board_id": self.server.board_id,
            "thread_id": tid,
            "rev": rev,
            "thread": body,
            "messages": messages,
            "before": before,
            "has_more": next_before is not None,
            "next_before": next_before,
        }

    def do_GET(self) -> None:
        if self.path == "/remote/v1/gateway/ready" and self.server.gateway_auth_token:
            self._send_json(200, {"ok": True})
            return
        key, ok = self._auth_direct("GET", b"", READ_ROLES)
        if not ok:
            return
        del key
        parsed = urlsplit(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        self._reply_pin = qs.get("reply", [""])[0]

        if path == "/remote/v1/health":
            self._send_json(200, {
                "ok": True,
                "board_id": self.server.board_id,
                "latest_change_seq": self.server.repository.latest_change_seq(),
            }, sign=True)
            return

        if path == "/remote/v1/changes":
            try:
                after = _int_param(_query_param(qs, "after"), default=0, lo=0, hi=MAX_SEQ, query=True)
                limit = _int_param(_query_param(qs, "limit"), default=200, lo=1, hi=MAX_PAGE, clamp=True, query=True)
            except ValueError:
                self._send_json(400, {"error": "invalid after or limit parameter"})
                return
            rows, latest, has_more = self.server.repository.read_changes_page(after_seq=after, limit=limit)
            self._send_json(200, {
                "board_id": self.server.board_id,
                "after": after,
                "latest_seq": latest,
                "has_more": has_more,
                "changes": rows,
            }, sign=True)
            return

        if path.startswith("/remote/v1/threads/") and path.endswith("/messages"):
            middle = path[len("/remote/v1/threads/"):-len("/messages")]
            tid = unquote(middle)
            if not tid or "/" in tid:
                self._send_json(400, {"error": "invalid thread id"})
                return
            try:
                limit = _int_param(_query_param(qs, "limit"), default=100, lo=1, hi=MAX_PAGE, clamp=True, query=True)
                before = _opt_int_param(_query_param(qs, "before"), lo=1, hi=MAX_SEQ, query=True)
            except ValueError:
                self._send_json(400, {"error": "invalid limit or before parameter"})
                return
            found = self.server.repository.get_thread(tid)
            if found is None:
                self._send_json(404, {"error": f"thread not found: {tid}"})
                return
            self._send_json(200, self._thread_page(tid, found, limit, before), sign=True)
            return

        if path == "/remote/v1/metrics":
            # this board's metric counts of a period (?from=&to= or ?days=), for a master's federated aggregation
            # (board/metrics_feedback.py): counts and ratios only, never what a thread said
            from . import periods
            try:
                lo, hi = periods.span({k: v for k, v in qs.items() if k in ("from", "to", "days")})
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)[:200]})
                return
            try:
                if self.server.metrics_provider is not None:
                    got = self.server.metrics_provider(lo, hi)
                else:
                    from . import metrics_feedback
                    got = metrics_feedback.local_metrics(config.DATA, lo, hi, self.server.board_id)
            except Exception as exc:
                self._send_json(500, {"error": f"couldn't count the period: {type(exc).__name__}"})
                return
            counts = got.get("counts") if isinstance(got, dict) else None
            self._send_json(200, {"board_id": self.server.board_id, "from": lo, "to": hi,
                                  "counts": counts if isinstance(counts, dict) else {},
                                  "kpis": got.get("kpis") if isinstance(got, dict) and isinstance(got.get("kpis"), dict) else {}},
                            sign=True)
            return

        if path == "/remote/v1/quota":
            if self.server.quota_manager is None:
                self._send_json(404, {"error": "quota digests disabled"})
                return
            digest = self.server.quota_manager.latest_local_digest() or self.server.quota_manager.compute_local_digest()
            self._send_json(200, {"board_id": self.server.board_id, "digest": digest}, sign=True)
            return

        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        raw = self._read_body()
        if raw is None:
            return
        path = urlsplit(self.path).path

        if path == "/remote/v1/commands":
            key, ok = self._auth_direct("POST", raw, READ_ROLES)
            if not ok:
                return
            try:
                cmd = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {"error": "invalid json body"})
                return
            if not isinstance(cmd, dict):
                self._send_json(400, {"error": "command body must be an object"})
                return
            try:
                cmd, self._reply_pin = hpke.receive(self.server.hpke_private_key, self.server.board_id, cmd)
            except ValueError:
                self._send_json(403, {"error": "encrypted command required"})
                return
            code, body, replayed = self._execute_command(key, cmd)
            if code == 200 and self.server.post_commit_hook is not None:
                self.server.post_commit_hook(self, body, replayed)
            self._send_json(code, body, sign=True)
            return

        if path in ("/remote/v1/gateway/deliver", "/remote/v1/gateway/v1/messages"):
            self._handle_gateway_deliver(raw, submission=path.endswith("/v1/messages"))
            return

        self._send_json(404, {"error": "not found"})

    def _gateway_state_snapshot(self, envelope: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        lazy_raw = envelope.get("lazy", False)
        if not isinstance(lazy_raw, bool):
            return 400, {"error": "lazy must be a boolean"}
        tab_raw = envelope.get("tab")
        tab: str | None = None
        if tab_raw is not None:
            if not isinstance(tab_raw, str) or tab_raw.strip() not in VALID_TABS:
                return 400, {"error": "tab must be need, working, waiting, paused, done, or all"}
            tab = tab_raw.strip()
        tid_raw = envelope.get("thread_id")
        tid: str | None = None
        if tid_raw is not None:
            if not isinstance(tid_raw, str) or not tid_raw.strip():
                return 400, {"error": "thread_id must be a non-empty string"}
            tid = tid_raw.strip()
        with store.lock:
            store.clear_expired_snoozes()
            all_threads = store.state.get("threads") or {}
            if tid is not None and tid not in all_threads:
                return 404, {"error": f"thread not found: {tid}"}
            now_s = time.time()
            msgs = store.state.get("messages") or []
            perms = store.state.get("permissions") or []
            tab_counts: dict[str, int] = {"need": 0, "working": 0, "paused": 0, "waiting": 0, "done": 0, "all": 0}
            for k, t in all_threads.items():
                if k == "ORCH" or not isinstance(t, dict):
                    continue
                t_tab = status.board_tab(t, msgs, perms, now_s)
                tab_counts[t_tab] = tab_counts.get(t_tab, 0) + 1
                tab_counts["all"] += 1
            if tid is not None:
                page = payload.page_state(store.state, only_tid=tid)
            elif tab is not None:
                page = payload.page_state(store.state, tabs={tab})
            else:
                page = payload.page_state(store.state, lazy=lazy_raw)
        return 200, {"board_id": self.server.board_id, "tabs": tab_counts, "state": page}

    def _gateway_folders_list(self, envelope: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        browse_raw = envelope.get("browse")
        if browse_raw is not None and not isinstance(browse_raw, str):
            return 400, {"error": "browse must be a string"}
        try:
            data = threads.folders_payload(browse=browse_raw)
        except PermissionError as exc:
            return 403, {"error": str(exc)}
        except ValueError as exc:
            return 400, {"error": str(exc)}
        return 200, {"board_id": self.server.board_id, **data}

    def _gateway_engines_list(self) -> tuple[int, dict[str, Any]]:
        offered = config.codex_catalog()
        listed = list(agents.ENGINES)
        if agents.fixture_enabled():
            listed.append(FIXTURE)
        engine_rows: list[dict[str, Any]] = [{"name": name, "missing": agents.engine_missing(name)} for name in listed]
        for row in engine_rows:
            if row["name"] == CODEX and offered:
                row["models"] = offered
        return 200, {"board_id": self.server.board_id, "default": agents.threads_engine(), "engines": engine_rows}

    def _gateway_permission_decide(self, key: Any, envelope: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        principal_issuer = str(getattr(getattr(key, "principal", None), "issuer", "") or "").strip().lower()
        if key.role not in PERMISSION_DECIDE_ROLES or principal_issuer not in ("federation", "browser", "user", "owner"):
            return 403, {"error": "only owner-role principals may decide permissions"}
        pid = str(envelope.get("id") or "").strip()
        if not pid:
            return 400, {"error": "permission id is required"}
        allow_raw = envelope.get("allow")
        if not isinstance(allow_raw, bool):
            return 400, {"error": "allow must be a boolean"}
        always_raw = envelope.get("always", False)
        if not isinstance(always_raw, bool):
            return 400, {"error": "always must be a boolean"}
        scope = str(envelope.get("scope") or "").strip().lower()
        if scope not in ("", "thread", "all"):
            return 400, {"error": "scope must be empty, 'thread', or 'all'"}
        clean = _sanitize_remote_payload({"message": str(envelope.get("message") or "")})
        message = str(clean.get("message") or "")[:2000]
        with store.lock:
            req = next((r for r in store.state["permissions"] if r["id"] == pid and r["state"] == "waiting"), None)
            if not req:
                return 409, {"error": "already answered", "id": pid}
            req["state"] = "allowed" if allow_raw else "denied"
            req["decidedAt"] = store.now()
            if message:
                req["message"] = message
            legacy = not req.get("proof_sha256")
            permissions.card_answered(req, allow_raw, always_raw, scope == "all", message)
            if allow_raw:
                permissions.engine_step_ran(req)
            decided_state = str(req["state"])
        if legacy:
            config.DECISIONS.mkdir(parents=True, exist_ok=True)
            (config.DECISIONS / f"{pid}.json").write_text(
                json.dumps({"allow": allow_raw, "message": message if allow_raw else permissions.no_message(req)}),
                encoding="utf-8",
            )
        try:
            (config.PENDING / f"{pid}.json").unlink()
        except FileNotFoundError:
            pass
        store.save_and_push()
        return 200, {"board_id": self.server.board_id, "ok": True, "id": pid, "state": decided_state}

    def _gateway_thread_stop(self, key: Any, envelope: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if key.role not in CONTROL_ROLES:
            return 403, {"error": f"role {key.role!r} is not permitted for thread.stop"}
        tid = str(envelope.get("thread_id") or "").strip()
        if not tid:
            return 400, {"error": "thread_id is required"}
        force_raw = envelope.get("force", False)
        if not isinstance(force_raw, bool):
            return 400, {"error": "force must be a boolean"}
        clean = _sanitize_remote_payload({"why": str(envelope.get("why") or "")})
        why = " ".join(str(clean.get("why") or "").split())[:200] or "stopped via federation gateway"
        with store.lock:
            exists = tid in store.state["threads"]
        if not exists:
            return 404, {"error": f"thread not found: {tid}"}
        by = "user" if key.role == "owner" else key.principal.id
        res = threadcontrol.stop_one(tid, why, by, force=force_raw)
        store.save_and_push()
        return 200, {"board_id": self.server.board_id, "ok": True, "thread_id": tid, "force": force_raw, **res}

    def _gateway_super_feed(self, envelope: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            limit = _int_param(envelope.get("limit"), default=20, lo=1, hi=200, clamp=True)
        except ValueError:
            return 400, {"error": "invalid limit"}
        raw_tier = envelope.get("tier")
        tier_val: int | None = None
        if raw_tier is not None:
            try:
                tier_val = _int_param(raw_tier, default=0, lo=0, hi=2)
            except ValueError:
                return 400, {"error": "tier must be 0, 1, or 2"}
        inc_cf = envelope.get("include_counterfactuals", True)
        if not isinstance(inc_cf, bool):
            return 400, {"error": "include_counterfactuals must be a boolean"}
        feed = super_agent.get_feed(limit=limit, tier=tier_val, include_counterfactuals=inc_cf)
        return 200, {"board_id": self.server.board_id, **feed}

    def _gateway_stats_summary(self, envelope: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        period = str(envelope.get("period") or "week").strip().lower()
        if period not in VALID_STATS_PERIODS:
            return 400, {"error": "period must be day, week, or month"}
        by = str(envelope.get("by") or "engine").strip().lower()
        if by not in usage.DIMS:
            return 400, {"error": f"unsupported stats dimension: {by}"}
        raw_filters = envelope.get("filters")
        if raw_filters is not None and not isinstance(raw_filters, dict):
            return 400, {"error": "filters must be an object"}
        filters: dict[str, list[str]] = {d: [] for d in usage.DIMS}
        if isinstance(raw_filters, dict):
            for d in usage.DIMS:
                val = raw_filters.get(d)
                if val is None:
                    continue
                if isinstance(val, list) and all(isinstance(x, str) for x in val):
                    filters[d] = list(val)
                else:
                    return 400, {"error": f"filter {d!r} must be a list of strings"}
        facts = statscache.current()
        if facts is not None:
            out: dict[str, Any] = dict(usage.stats(period, by, filters, facts["runs"], facts["at"]))
            out.update(
                metrics=stats.report(period, filters, facts["stats"], facts["at"], facts["legacy"]),
                usage=facts["usage"],
                cleanup=facts["cleanup"],
                scorecard=scorecard.report(facts, 1 if period == "day" else 7, filters, ""),
            )
        else:
            out = dict(usage.stats(period, by, filters))
            out.update(
                metrics=stats.report(period, filters),
                usage=usage.summary_with_compaction(),
                cleanup=cleanup.totals(),
            )
        return 200, {"board_id": self.server.board_id, "period": period, "by": by, "stats": out}

    def _deliver_gateway_outcome(
        self,
        deliver_result: Callable[[dict[str, Any]], None],
        code: int,
        body: dict[str, Any],
    ) -> None:
        gw_status = (
            "delivered" if code == 200 else
            "conflict" if code == 409 else
            "expired" if code == 410 else
            "rejected" if code in (400, 401, 403, 404, 422) else
            "retry"
        )
        inner_receipt = self._sign_if_configured(body) if code == 200 else body
        deliver_result({
            "status": gw_status,
            "recipient_http_status": code,
            "receipt": inner_receipt,
        })

    def _handle_gateway_deliver(self, raw: bytes, *, submission: bool) -> None:
        if self._refuse_local_agent():
            return
        expected_tok = self.server.gateway_auth_token
        if submission and not expected_tok:
            self._send_json(403, {"error": "gateway backend disabled"})
            return
        if expected_tok:
            presented = str(self.headers.get("Authorization") or "")
            if not presented.startswith("Bearer ") or not hmac.compare_digest(presented[7:], expected_tok):
                self._send_json(401, {"error": "invalid gateway bearer token"})
                return
        try:
            gw_msg = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, {"error": "invalid gateway json body"})
            return
        if not isinstance(gw_msg, dict):
            self._send_json(400, {"error": "gateway envelope must be an object"})
            return
        if submission:
            try:
                gw_msg = {
                    "payload": json.loads(gw_msg["input"]["packet"]),
                    "operation": gw_msg["operation"],
                    "recipient_id": gw_msg["recipientId"],
                    "idempotency_key": gw_msg["messageId"],
                }
            except (KeyError, TypeError, ValueError):
                self._send_json(400, {"error": "invalid gateway submission"})
                return
        packet = gw_msg.get("payload")
        if not isinstance(packet, dict):
            self._send_json(400, {"error": "missing signed inner payload"})
            return

        operation = str(gw_msg.get("operation") or "").strip()
        recipient_id = str(gw_msg.get("recipient_id") or "").strip()
        idempotency_key = str(gw_msg.get("idempotency_key") or "").strip()
        if recipient_id != self.server.expected_recipient_id:
            self._send_json(403, {"error": "gateway recipient mismatch"})
            return

        key, envelope, err = verify_envelope(
            packet,
            self.server.board_id,
            self.server.key_store.resolve,
            expected_operation=operation,
            expected_recipient_id=recipient_id,
            expected_idempotency_key=idempotency_key,
            replay_cache=self.server.replay_cache,
            min_ts=self.server.started_at,
        )
        if key is None or envelope is None:
            self._send_json(401, {"error": err})
            return

        try:
            envelope, reply = hpke.receive(self.server.hpke_private_key, self.server.board_id, envelope)
        except ValueError:
            self._send_json(401, {"error": "encrypted gateway request required"})
            return

        def deliver_result(result: dict[str, Any]) -> None:
            context = db.canonical(["gateway", recipient_id, operation, idempotency_key])
            result = hpke.seal(reply, result, context)
            # Board completes synchronously. The durable inbox owns replay.
            if submission:
                result = {
                    "taskId": idempotency_key, "contextId": idempotency_key,
                    "state": "completed", "version": 1,
                    "result": {"boardResult": db.canonical(result)},
                }
            self._send_json(200, result)

        inner_op = str(envelope.get("op") or "").strip()

        if operation == "board.changes.pull":
            if inner_op != "changes.pull":
                self._send_json(400, {"error": "gateway operation disagrees with inner op"})
                return
            if key.role not in READ_ROLES:
                self._send_json(403, {"error": "forbidden"})
                return
            try:
                after = _int_param(envelope.get("after"), default=0, lo=0, hi=MAX_SEQ)
                limit = _int_param(envelope.get("limit"), default=200, lo=1, hi=MAX_PAGE, clamp=True)
            except ValueError:
                self._send_json(400, {"error": "invalid after or limit"})
                return
            rows, latest, has_more = self.server.repository.read_changes_page(after_seq=after, limit=limit)
            inner_receipt = self._sign_if_configured({
                "board_id": self.server.board_id,
                "after": after,
                "latest_seq": latest,
                "has_more": has_more,
                "changes": rows,
            })
            deliver_result({
                "status": "delivered",
                "recipient_http_status": 200,
                "receipt": inner_receipt,
            })
            return

        if operation == "board.thread.messages":
            if inner_op != "thread.messages":
                self._send_json(400, {"error": "gateway operation disagrees with inner op"})
                return
            if key.role not in READ_ROLES:
                self._send_json(403, {"error": "forbidden"})
                return
            tid = str(envelope.get("thread_id") or "")
            try:
                limit = _int_param(envelope.get("limit"), default=100, lo=1, hi=MAX_PAGE, clamp=True)
                before = _opt_int_param(envelope.get("before"), lo=1, hi=MAX_SEQ)
            except ValueError:
                self._send_json(400, {"error": "invalid limit or before"})
                return
            found = self.server.repository.get_thread(tid)
            if found is None:
                deliver_result({
                    "status": "rejected",
                    "recipient_http_status": 404,
                    "receipt": {"error": f"thread not found: {tid}"},
                })
                return
            inner_receipt = self._sign_if_configured(self._thread_page(tid, found, limit, before))
            deliver_result({
                "status": "delivered",
                "recipient_http_status": 200,
                "receipt": inner_receipt,
            })
            return

        if operation == "board.quota.digest":
            if inner_op != "quota.digest":
                self._send_json(400, {"error": "gateway operation disagrees with inner op"})
                return
            if key.role not in READ_ROLES:
                self._send_json(403, {"error": "forbidden"})
                return
            if self.server.quota_manager is None:
                deliver_result({
                    "status": "rejected",
                    "recipient_http_status": 404,
                    "receipt": {"error": "quota digests disabled"},
                })
                return
            digest = self.server.quota_manager.latest_local_digest() or self.server.quota_manager.compute_local_digest()
            inner_receipt = self._sign_if_configured({"board_id": self.server.board_id, "digest": digest})
            deliver_result({
                "status": "delivered",
                "recipient_http_status": 200,
                "receipt": inner_receipt,
            })
            return

        if operation == "board.state.snapshot":
            if inner_op != "state.snapshot":
                self._send_json(400, {"error": "gateway operation disagrees with inner op"})
                return
            if key.role not in READ_ROLES:
                self._send_json(403, {"error": "forbidden"})
                return
            code, body = self._gateway_state_snapshot(envelope)
            self._deliver_gateway_outcome(deliver_result, code, body)
            return

        if operation == "board.folders.list":
            if inner_op != "folders.list":
                self._send_json(400, {"error": "gateway operation disagrees with inner op"})
                return
            if key.role not in READ_ROLES:
                self._send_json(403, {"error": "forbidden"})
                return
            code, body = self._gateway_folders_list(envelope)
            self._deliver_gateway_outcome(deliver_result, code, body)
            return

        if operation == "board.engines.list":
            if inner_op != "engines.list":
                self._send_json(400, {"error": "gateway operation disagrees with inner op"})
                return
            if key.role not in READ_ROLES:
                self._send_json(403, {"error": "forbidden"})
                return
            code, body = self._gateway_engines_list()
            self._deliver_gateway_outcome(deliver_result, code, body)
            return

        if operation == "board.permission.decide":
            if inner_op != "permission.decide":
                self._send_json(400, {"error": "gateway operation disagrees with inner op"})
                return
            code, body = self._gateway_permission_decide(key, envelope)
            if code == 403:
                self._send_json(403, body)
                return
            self._deliver_gateway_outcome(deliver_result, code, body)
            return

        if operation == "board.thread.stop":
            if inner_op != "thread.stop":
                self._send_json(400, {"error": "gateway operation disagrees with inner op"})
                return
            code, body = self._gateway_thread_stop(key, envelope)
            if code == 403:
                self._send_json(403, body)
                return
            self._deliver_gateway_outcome(deliver_result, code, body)
            return

        if operation == "board.super.feed":
            if inner_op != "super.feed":
                self._send_json(400, {"error": "gateway operation disagrees with inner op"})
                return
            if key.role not in READ_ROLES:
                self._send_json(403, {"error": "forbidden"})
                return
            code, body = self._gateway_super_feed(envelope)
            self._deliver_gateway_outcome(deliver_result, code, body)
            return

        if operation == "board.stats.summary":
            if inner_op != "stats.summary":
                self._send_json(400, {"error": "gateway operation disagrees with inner op"})
                return
            if key.role not in READ_ROLES:
                self._send_json(403, {"error": "forbidden"})
                return
            code, body = self._gateway_stats_summary(envelope)
            self._deliver_gateway_outcome(deliver_result, code, body)
            return

        if not operation.startswith("board.command.") or operation != f"board.command.{inner_op}":
            self._send_json(400, {"error": "gateway operation disagrees with inner command op"})
            return

        code, body, replayed = self._execute_command(key, envelope)
        if code == 200 and self.server.post_commit_hook is not None:
            self.server.post_commit_hook(self, body, replayed)
        gw_status = (
            "delivered" if code == 200 else
            "conflict" if code == 409 else
            "expired" if code == 410 else
            "rejected" if code in (400, 401, 403, 404, 422) else
            "retry"
        )
        inner_receipt = self._sign_if_configured(body) if code == 200 else body
        deliver_result({
            "status": gw_status,
            "recipient_http_status": code,
            "replayed": replayed,
            "receipt": inner_receipt,
        })


def start_server(
    host: str,
    port: int,
    *,
    board_id: str,
    repository: db.SqliteBoardStore,
    key_store: FederationKeyStore,
    lease: MasterLease | None = None,
    quota_manager: QuotaDigestManager | None = None,
    hpke_private_key: str = "",
    node_private_key_b64: str = "",
    gateway_auth_token: str = "",
    gateway_recipient_id: str = "",
    max_concurrent: int = 32,
    request_timeout_s: float = 5.0,
    enforce_start_time: bool = True,
    mutation_hook: Callable[[dict[str, Any]], None] | None = None,
    thread_defaults: Callable[[], dict[str, Any]] | None = None,
    post_commit_hook: Callable[[RemoteFederationHandler, dict[str, Any], bool], None] | None = None,
    metrics_provider: Callable[[float, float], dict[str, Any]] | None = None,
) -> RemoteFederationServer:
    """Start a RemoteFederationServer on a background daemon thread and return it."""
    srv = RemoteFederationServer(
        (host, int(port)),
        board_id=board_id,
        repository=repository,
        key_store=key_store,
        lease=lease,
        quota_manager=quota_manager,
        hpke_private_key=hpke_private_key,
        node_private_key_b64=node_private_key_b64,
        gateway_auth_token=gateway_auth_token,
        gateway_recipient_id=gateway_recipient_id,
        max_concurrent=max_concurrent,
        request_timeout_s=request_timeout_s,
        enforce_start_time=enforce_start_time,
        mutation_hook=mutation_hook,
        thread_defaults=thread_defaults,
        post_commit_hook=post_commit_hook,
        metrics_provider=metrics_provider,
    )
    threading.Thread(target=srv.serve_forever, daemon=True, name=f"federation-http-{board_id}").start()
    return srv

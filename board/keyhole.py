"""Keyhole Blind Proxy v1: local loopback / Unix-socket credential-injecting proxy.

Workers authenticate to Keyhole with a scoped opaque lease token (never an upstream API key).
Keyhole validates the lease against SQLite ``resource_grants`` and ``policy_rules``, enforces
strict fail-closed upstream host/method/path allowlists, resolves the real secret from the
pluggable ``SecretResolver`` (supporting Azure Key Vault via ``board/fleet_secrets.py``, ``env://``,
and ``file://``), injects the real upstream credential header without following redirects,
redacts any echoed secret material from responses and error logs, and records an immutable audit
event in SQLite ``audit_events`` (plus optional JSONL).
"""
from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
import dataclasses
import datetime
import errno
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import socket
import socketserver
import ssl
import stat
import sys
import threading
import time
from typing import Any
from urllib.parse import quote, quote_plus, unquote, urlparse
import uuid
import zlib

from . import config, db, fleet_secrets, resources, store

REDACTED = fleet_secrets.REDACTED
DEFAULT_CACHE_TTL_S = 300.0
DEFAULT_UPSTREAM_TIMEOUT_S = 30.0
MAX_REQUEST_BODY_BYTES = 10 * 1024 * 1024
MAX_RESPONSE_BODY_BYTES = 16 * 1024 * 1024

_UMASK_LOCK = threading.Lock()

_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
})
_STRIP_REQUEST_HEADERS = _HOP_BY_HOP_HEADERS | frozenset({
    "accept-encoding",
    "authorization",
    "host",
    "x-keyhole-lease",
    "x-keyhole-target",
    # Method / URL override headers let a lease holder bypass the grant's method and path allowlists on
    # upstream frameworks that honour them (TRACE via override reflects the injected credential).
    "x-http-method-override",
    "x-http-method",
    "x-method-override",
    "x-original-url",
    "x-rewrite-url",
})
_STRIP_RESPONSE_HEADERS = _HOP_BY_HOP_HEADERS | frozenset({
    "authorization",
    "proxy-authorization",
})


class _UpstreamResponseTooLarge(Exception):
    """Raised when an upstream response exceeds the configured byte limit (raw or decompressed)."""


class _UpstreamEncodingError(Exception):
    """Raised when an upstream Content-Encoding cannot be safely decoded for secret redaction."""


def _decompress_stream(data: bytes, wbits: int, max_bytes: int, *, multi_member: bool = False) -> bytes:
    chunks: list[bytes] = []
    total = 0
    remaining_in = data
    while remaining_in:
        budget = max_bytes - total
        decomp = zlib.decompressobj(wbits)
        part = decomp.decompress(remaining_in, budget + 1)
        total += len(part)
        if total > max_bytes or decomp.unconsumed_tail:
            raise _UpstreamResponseTooLarge("decompressed upstream response exceeded size limit")
        chunks.append(part)
        tail = decomp.flush(max_bytes - total + 1)
        total += len(tail)
        if total > max_bytes:
            raise _UpstreamResponseTooLarge("decompressed upstream response exceeded size limit")
        chunks.append(tail)
        if not decomp.eof:
            raise _UpstreamEncodingError("truncated compressed upstream response")
        if multi_member and decomp.unused_data:
            remaining_in = decomp.unused_data
        else:
            break
    return b"".join(chunks)


def _decode_response_body(raw_body: bytes, encoding_headers: list[str], max_bytes: int) -> tuple[bytes, bool]:
    """Decompress gzip/deflate upstream responses with a strict size cap so redaction cannot be bypassed."""
    tokens: list[str] = []
    for hdr in encoding_headers:
        for tok in hdr.split(","):
            name = tok.strip().lower()
            if name and name != "identity":
                tokens.append(name)
    if not tokens:
        return raw_body, False
    if not raw_body:
        for enc in tokens:
            if enc not in ("gzip", "x-gzip", "deflate"):
                raise _UpstreamEncodingError(f"unsupported Content-Encoding: {enc}")
        return raw_body, True
    body = raw_body
    for enc in reversed(tokens):
        if enc in ("gzip", "x-gzip"):
            try:
                body = _decompress_stream(body, 16 + zlib.MAX_WBITS, max_bytes, multi_member=True)
            except zlib.error as exc:
                raise _UpstreamEncodingError(f"invalid gzip upstream response: {type(exc).__name__}") from None
        elif enc == "deflate":
            try:
                body = _decompress_stream(body, zlib.MAX_WBITS, max_bytes)
            except zlib.error:
                try:
                    body = _decompress_stream(body, -zlib.MAX_WBITS, max_bytes)
                except zlib.error as exc:
                    raise _UpstreamEncodingError(f"invalid deflate upstream response: {type(exc).__name__}") from None
        else:
            raise _UpstreamEncodingError(f"unsupported Content-Encoding: {enc}")
    return body, True


class SecretResolutionError(Exception):
    """Raised when a secret reference cannot be resolved. Never carries secret values."""


_B64_CHAR = "A-Za-z0-9+/_\\-"
_COMPRESSION_MAGIC: tuple[tuple[bytes, int], ...] = (
    (b"\x1f\x8b", 16 + zlib.MAX_WBITS),
    (b"\x78\x01", zlib.MAX_WBITS),
    (b"\x78\x5e", zlib.MAX_WBITS),
    (b"\x78\x9c", zlib.MAX_WBITS),
    (b"\x78\xda", zlib.MAX_WBITS),
)
_MAX_SNIFF_ATTEMPTS = 64
_MAX_SNIFF_BYTES = 4 * 1024 * 1024


def _base64_cores(data: bytes) -> list[str]:
    """Base64 / base64url runs that appear whenever ``data`` is encoded at any of the three byte alignments.

    A secret embedded after a prefix (``Bearer <secret>``) lands at an arbitrary offset modulo 3, so encoding the
    secret alone would miss it. For each alignment keep only the characters fully determined by secret bytes."""
    cores: list[str] = []
    for shift in range(3):
        padded = b"\0" * shift + data
        full_groups = len(padded) // 3
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            encoded = encode(padded[: full_groups * 3]).decode("ascii")
            core = encoded[4:] if shift else encoded
            if len(core) >= 8:
                cores.append(core)
    return cores


class SecretRedactor:
    """Scrubs resolved secret values (and common encodings) from text, bytes, and headers.

    Literal variants cover raw, JSON-escaped, \\u-escaped, URL / fully percent-encoded (both cases), hex (both
    cases) and reversed forms. Base64 / base64url at every alignment is matched by pattern, widened by one base64
    group on each side so the partially determined edge characters go too."""

    def __init__(self, secret: fleet_secrets.Secret | None = None) -> None:
        self._variants: list[str] = []
        self._byte_variants: list[bytes] = []
        self._cores: set[str] = set()
        self._pattern: re.Pattern[str] | None = None
        self._byte_pattern: re.Pattern[bytes] | None = None
        if secret is not None:
            self.add(secret)

    def add(self, secret: fleet_secrets.Secret) -> None:
        raw = secret.reveal()
        candidates: list[str] = [raw]
        if raw:
            candidates.append(json.dumps(raw)[1:-1])
            candidates.append(quote(raw, safe=""))
            candidates.append(quote_plus(raw))
            candidates.append(base64.b64encode(raw.encode("utf-8")).decode("ascii"))
            try:
                parsed = json.loads(raw)
                candidates.extend(_json_strings(parsed))
            except ValueError:
                pass
        base_forms = [c for c in candidates if c]
        for form in base_forms:
            data = form.encode("utf-8")
            candidates.append(data.hex())
            candidates.append(data.hex().upper())
            candidates.append("".join(f"%{b:02X}" for b in data))
            candidates.append("".join(f"%{b:02x}" for b in data))
            candidates.append(form[::-1])
            candidates.append("".join(f"\\u{ord(ch):04x}" for ch in form if ord(ch) < 0x10000))
            candidates.append("".join(f"\\u{ord(ch):04X}" for ch in form if ord(ch) < 0x10000))
            if len(data) >= 6:
                self._cores.update(_base64_cores(data))
        merged = {x for x in (*self._variants, *candidates) if len(x) >= 4}
        self._variants = sorted(merged, key=len, reverse=True)
        self._byte_variants = [v.encode("utf-8") for v in self._variants]
        if self._cores:
            alternation = "|".join(re.escape(c) for c in sorted(self._cores, key=len, reverse=True))
            text_re = f"[{_B64_CHAR}]{{0,4}}(?:{alternation})[{_B64_CHAR}]{{0,4}}={{0,2}}"
            self._pattern = re.compile(text_re)
            self._byte_pattern = re.compile(text_re.encode("ascii"))

    def contains(self, data: bytes) -> bool:
        """True when ``data`` holds the secret in any redactable encoding."""
        if not data:
            return False
        if any(v in data for v in self._byte_variants):
            return True
        return bool(self._byte_pattern is not None and self._byte_pattern.search(data))

    def scrub_text(self, text: str) -> tuple[str, int]:
        count = 0
        out = text
        for variant in self._variants:
            hits = out.count(variant)
            if hits:
                count += hits
                out = out.replace(variant, REDACTED)
        if self._pattern is not None:
            out, hits = self._pattern.subn(REDACTED, out)
            count += hits
        return out, count

    def scrub_bytes(self, data: bytes) -> tuple[bytes, int]:
        if not data or not self._byte_variants:
            return data, 0
        marker = REDACTED.encode("utf-8")
        count = 0
        out = data
        for variant in self._byte_variants:
            hits = out.count(variant)
            if hits:
                count += hits
                out = out.replace(variant, marker)
        if self._byte_pattern is not None:
            out, hits = self._byte_pattern.subn(marker, out)
            count += hits
        return out, count


def _compressed_secret_inside(body: bytes, redactor: SecretRedactor) -> bool:
    """Detect a secret hidden in a gzip / zlib stream the upstream did not declare (no Content-Encoding, or a
    stream embedded mid-body). Such a body cannot be scrubbed in place, so the caller refuses it."""
    attempts = 0
    for magic, wbits in _COMPRESSION_MAGIC:
        start = body.find(magic)
        while start != -1 and attempts < _MAX_SNIFF_ATTEMPTS:
            attempts += 1
            try:
                inflated = zlib.decompressobj(wbits).decompress(body[start:], _MAX_SNIFF_BYTES)
            except zlib.error:
                inflated = b""
            if inflated and (redactor.contains(inflated) or _compressed_secret_inside_once(inflated, redactor)):
                return True
            start = body.find(magic, start + 1)
    return False


def _compressed_secret_inside_once(data: bytes, redactor: SecretRedactor) -> bool:
    """One extra level for double compression (gzip inside gzip) without unbounded recursion."""
    for magic, wbits in _COMPRESSION_MAGIC:
        start = data.find(magic)
        if start != -1:
            try:
                inner = zlib.decompressobj(wbits).decompress(data[start:], _MAX_SNIFF_BYTES)
            except zlib.error:
                continue
            if redactor.contains(inner):
                return True
    return False


def _json_strings(obj: Any) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in _json_strings(v)]
    if isinstance(obj, list):
        return [s for item in obj for s in _json_strings(item)]
    return []


VaultFactory = Callable[[str], fleet_secrets.VaultSource]
SchemeHandler = Callable[[str], fleet_secrets.Secret]


class SecretResolver:
    """Resolve ``akv://``, ``env://``, and ``file://`` references into ``fleet_secrets.Secret`` objects.

    ``akv://`` delegates to ``board.fleet_secrets.KeyVaultSource`` (or an injected ``VaultSource``
    factory) with a RAM-only TTL cache (default 300s).
    """

    def __init__(
        self,
        *,
        vault_factory: VaultFactory | None = None,
        environ: Mapping[str, str] | None = None,
        cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
        extra_handlers: Mapping[str, SchemeHandler] | None = None,
    ) -> None:
        self._vault_factory: VaultFactory = vault_factory or (lambda vault: fleet_secrets.KeyVaultSource(vault))
        self._environ = environ
        self._cache_ttl_s = max(0.0, float(cache_ttl_s))
        self._clock = clock
        self._extra_handlers: dict[str, SchemeHandler] = dict(extra_handlers or {})
        self._lock = threading.Lock()
        self._vaults: dict[str, fleet_secrets.VaultSource] = {}
        self._cache: dict[str, tuple[float, fleet_secrets.Secret]] = {}

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def resolve(self, secret_ref: str) -> fleet_secrets.Secret:
        normalized = resources.validate_secret_ref(secret_ref)
        if not normalized:
            raise SecretResolutionError("resource has no secret_ref")
        scheme, rest = normalized.split("://", 1)
        if scheme in self._extra_handlers:
            return self._resolve_cached(normalized, lambda: self._extra_handlers[scheme](rest))
        if scheme == "akv":
            vault_name, secret_name = rest.split("/", 1)
            return self._resolve_cached(normalized, lambda: self._get_akv(vault_name, secret_name))
        if scheme == "env":
            return self._get_env(rest)
        if scheme == "file":
            return self._get_file(rest)
        raise SecretResolutionError(f"no runtime resolver configured for scheme {scheme!r}")

    def _resolve_cached(self, key: str, loader: Callable[[], fleet_secrets.Secret]) -> fleet_secrets.Secret:
        now = self._clock()
        if self._cache_ttl_s > 0:
            with self._lock:
                entry = self._cache.get(key)
                if entry is not None and entry[0] > now:
                    return entry[1]
        secret = loader()
        if self._cache_ttl_s > 0:
            with self._lock:
                self._cache[key] = (now + self._cache_ttl_s, secret)
        return secret

    def _get_akv(self, vault_name: str, secret_name: str) -> fleet_secrets.Secret:
        with self._lock:
            source = self._vaults.get(vault_name)
            if source is None:
                source = self._vault_factory(vault_name)
                self._vaults[vault_name] = source
        try:
            return source.get(secret_name)
        except fleet_secrets.FleetSecretsError as exc:
            raise SecretResolutionError(f"vault resolution failed for akv://{vault_name}/{secret_name}: {exc}") from None
        except Exception as exc:
            raise SecretResolutionError(
                f"vault resolution failed for akv://{vault_name}/{secret_name} ({type(exc).__name__})"
            ) from None

    def _get_env(self, var_name: str) -> fleet_secrets.Secret:
        env = os.environ if self._environ is None else self._environ
        val = env.get(var_name)
        if val is None or not str(val).strip():
            raise SecretResolutionError(f"environment secret env://{var_name} is unset or empty")
        return fleet_secrets.Secret(str(val).strip())

    def _get_file(self, raw_path: str) -> fleet_secrets.Secret:
        path = Path(raw_path)
        for candidate in (path, *path.parents):
            if candidate.is_symlink():
                raise SecretResolutionError("file:// secret_ref refuses symlinks")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        fd = -1
        try:
            fd = os.open(str(path), flags)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise SecretResolutionError("file:// secret_ref does not point to a regular file")
            with os.fdopen(fd, "r", encoding="utf-8") as fh:
                fd = -1
                text = fh.read().strip()
        except SecretResolutionError:
            raise
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SecretResolutionError("file:// secret_ref refuses symlinks") from None
            raise SecretResolutionError(f"cannot read file:// secret_ref ({type(exc).__name__})") from None
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if not text:
            raise SecretResolutionError("file:// secret_ref is empty")
        return fleet_secrets.Secret(text)


@dataclasses.dataclass(frozen=True)
class ProxyResponse:
    status: int
    headers: list[tuple[str, str]]
    body: bytes
    decision: str
    deny_reason: str = ""
    redactions: int = 0


def _is_loopback_host(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".").strip("[]")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


HostResolver = Callable[[str, int], list[str]]


def _system_resolve(host: str, port: int) -> list[str]:
    return [str(info[4][0]) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


class _AddressBlocked(Exception):
    """The upstream name resolves to an address the resource is not allowed to reach."""


def _pin_upstream_address(hostname: str, port: int, resource: dict[str, Any], resolve: HostResolver) -> str:
    """Resolve the upstream once and return the address to connect to.

    Defeats DNS rebinding and SSRF to internal services: every address a *name* resolves to must be public unless
    the resource opts in with ``meta.allow_private_network``; a name never reaches link-local (cloud metadata),
    multicast or unspecified addresses. An IP literal the operator allowlisted may be private or loopback (it was
    chosen on purpose), link-local only with the opt-in, and
    ``localhost`` must resolve to loopback only. The caller connects to the returned address, so a second lookup by
    the HTTP client cannot swap the target after this check."""
    meta_raw = resource.get("meta")
    meta: dict[str, Any] = meta_raw if isinstance(meta_raw, dict) else {}
    allow_private = meta.get("allow_private_network") is True
    literal = True
    try:
        ipaddress.ip_address(hostname)
        addresses = [hostname]
    except ValueError:
        literal = False
        try:
            addresses = resolve(hostname, port)
        except (OSError, UnicodeError) as exc:
            raise _AddressBlocked(f"dns_resolution_failed ({type(exc).__name__})") from None
    if not addresses:
        raise _AddressBlocked("dns_resolution_failed (no address)")
    for addr in addresses:
        try:
            ip = ipaddress.ip_address(str(addr).split("%", 1)[0])
        except ValueError:
            raise _AddressBlocked("dns_resolution_failed (bad address)") from None
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if ip.is_global and not ip.is_multicast:
            continue
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            # Cloud metadata lives here: a *name* never reaches it; a literal needs the explicit opt-in.
            if literal and allow_private:
                continue
            raise _AddressBlocked(f"upstream address {ip} is link-local, multicast or unspecified")
        if allow_private:
            continue
        if literal or (hostname == "localhost" and ip.is_loopback):
            continue
        raise _AddressBlocked(f"upstream name {hostname} resolves to non-public address {ip}")
    return str(addresses[0]).split("%", 1)[0]


def _host_key(hostname: str, port: int | None, scheme: str) -> tuple[str, str]:
    """Return (host_only, host_with_port) normalized forms for allowlist matching."""
    host = hostname.lower().rstrip(".")
    host_fmt = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    effective_port = default_port if port is None else port
    host_port = f"{host_fmt}:{effective_port}"
    return host_fmt, host_port


def _host_in_allowlist(hostname: str, port: int | None, scheme: str, allowlist: set[str]) -> bool:
    _, host_port = _host_key(hostname, port, scheme)
    return resources.host_matches_allowlist(host_port, allowlist, scheme=scheme)


def _resource_allowlist(resource: dict[str, Any]) -> set[str]:
    allowed = {resources.normalize_host(h) for h in (resource.get("allowed_hosts") or [])}
    if not allowed and resource.get("uri"):
        parsed = urlparse(str(resource["uri"]))
        if parsed.scheme in ("http", "https") and parsed.hostname:
            _, host_port = _host_key(parsed.hostname, parsed.port, parsed.scheme)
            allowed.add(host_port)
    return allowed


def _validate_scheme_and_uri_constraints(
    scheme: str,
    hostname: str,
    port: int,
    resource: dict[str, Any],
    *,
    allow_insecure_http: bool,
) -> tuple[str, str] | None:
    """Enforce HTTPS-by-default for non-loopback targets and preserve resource['uri'] scheme & port constraints."""
    raw_uri = str(resource.get("uri") or "").strip()
    if raw_uri:
        parsed_uri = urlparse(raw_uri)
        uri_scheme = parsed_uri.scheme.lower()
        uri_host = (parsed_uri.hostname or "").lower().rstrip(".")
        if uri_scheme in ("http", "https") and uri_host:
            uri_port = parsed_uri.port if parsed_uri.port is not None else (443 if uri_scheme == "https" else 80)
            if uri_scheme == "https" and scheme != "https":
                return "insecure_scheme", "resource requires https; cleartext http is forbidden"
            if hostname == uri_host:
                if scheme != uri_scheme:
                    return "scheme_mismatch", f"target scheme {scheme} does not match resource uri scheme {uri_scheme}"
                if port != uri_port:
                    explicit_hosts = {resources.normalize_host(h) for h in (resource.get("allowed_hosts") or [])}
                    _, target_host_port = _host_key(hostname, port, scheme)
                    if target_host_port not in explicit_hosts:
                        return "port_mismatch", f"target port {port} does not match resource uri port {uri_port}"
    if scheme != "https":
        meta_raw = resource.get("meta")
        meta: dict[str, Any] = meta_raw if isinstance(meta_raw, dict) else {}
        http_opted_in = allow_insecure_http or (meta.get("allow_insecure_http") is True)
        if not (_is_loopback_host(hostname) or http_opted_in):
            return "insecure_scheme", "cleartext http is forbidden for non-loopback targets; use https"
    return None


def _is_expired(expires_at: str | None) -> bool:
    if not expires_at:
        return False
    try:
        parsed = datetime.datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    if parsed.tzinfo is None:
        return True
    return parsed <= datetime.datetime.now(datetime.UTC)


def _path_allowed(path: str, patterns: list[str]) -> bool:
    if not patterns:
        return True
    return resources._path_matches_patterns(path, patterns)


def _validate_target_url(target_url: str) -> tuple[str, str, int, str, str]:
    """Validate and parse an upstream target URL. Returns (scheme, hostname, port, normalized_path, path_with_query)."""
    raw = str(target_url or "").strip()
    if not raw or any(c in raw for c in ("\r", "\n", "\0")):
        raise ValueError("missing or malformed target URL")
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("target URL must use http or https")
    if parsed.username or parsed.password:
        raise ValueError("target URL must not contain embedded credentials")
    if parsed.fragment:
        raise ValueError("target URL must not contain a fragment")
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise ValueError("target URL missing hostname")
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    raw_path = parsed.path or "/"
    try:
        norm_path = resources.normalize_request_path(raw_path)
    except resources.ResourceValidationError as exc:
        raise ValueError(str(exc)) from None
    decoded_raw = unquote(raw_path)
    forward_path = f"{norm_path}/" if (decoded_raw.endswith("/") and norm_path != "/") else norm_path
    quoted_path = quote(forward_path, safe="/:@!$&'()*+,;=-._~")
    query = quote(parsed.query, safe="/?:@!$&'()*+,;=-._~%") if parsed.query else ""
    path_with_query = f"{quoted_path}?{query}" if query else quoted_path
    return scheme, hostname, port, norm_path, path_with_query


class KeyholeProxy:
    """Core blind-proxy engine shared by TCP loopback and Unix-socket servers."""

    def __init__(
        self,
        store: db.SqliteBoardStore,
        resolver: SecretResolver | None = None,
        *,
        audit_log_path: Path | None = None,
        upstream_timeout_s: float = DEFAULT_UPSTREAM_TIMEOUT_S,
        ssl_context: ssl.SSLContext | None = None,
        require_explicit_policy: bool = False,
        allow_insecure_http: bool = False,
        host_resolver: HostResolver | None = None,
    ) -> None:
        self.store = store
        self.resolver = resolver or SecretResolver()
        self.audit_log_path = audit_log_path
        self.upstream_timeout_s = max(0.5, float(upstream_timeout_s))
        self.ssl_context = ssl_context
        self.require_explicit_policy = require_explicit_policy
        self.allow_insecure_http = bool(allow_insecure_http)
        self.host_resolver: HostResolver = host_resolver or _system_resolve
        self._audit_lock = threading.Lock()

    def _audit(
        self,
        *,
        req_id: str,
        principal_id: str,
        grant_id: str,
        resource_id: str,
        target_host: str,
        method: str,
        path_template: str,
        decision: str,
        deny_reason: str = "",
        policy_rule_id: str = "",
        upstream_status: int = 0,
        latency_ms: float = 0.0,
        redactions: int = 0,
        redactor: SecretRedactor | None = None,
    ) -> None:
        clean_reason = deny_reason
        if redactor is not None and clean_reason:
            clean_reason, _ = redactor.scrub_text(clean_reason)
        payload = {
            "req_id": req_id,
            "grant_id": grant_id,
            "resource_id": resource_id,
            "target_host": target_host,
            "method": method,
            "path": path_template,
            "decision": decision,
            "deny_reason": clean_reason,
            "policy_rule_id": policy_rule_id,
            "upstream_status": upstream_status,
            "latency_ms": round(latency_ms, 2),
            "redactions": redactions,
        }
        kind = f"keyhole_{decision}"
        try:
            self.store.event(
                thread="KEYHOLE",
                principal=principal_id or "anonymous",
                kind=kind,
                correlation=req_id,
                cause=grant_id or resource_id or "keyhole",
                ext=payload,
            )
        except Exception as exc:
            logging.getLogger(__name__).debug("keyhole audit_events write failed: %s", type(exc).__name__)
        if self.audit_log_path is not None:
            record = {
                "ts": db.utc_stamp(),
                "principal_id": principal_id or "anonymous",
                **payload,
            }
            line = json.dumps(record, ensure_ascii=True, sort_keys=True) + "\n"
            with self._audit_lock:
                self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.audit_log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)

    @staticmethod
    def _extract_lease_token(headers: Mapping[str, str]) -> str:
        lowered = {k.lower(): v for k, v in headers.items()}
        direct = (lowered.get("x-keyhole-lease") or "").strip()
        if direct:
            return direct
        auth = (lowered.get("authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return ""

    @staticmethod
    def _json_error(status: int, code: str, message: str) -> ProxyResponse:
        body = json.dumps({"error": code, "message": message}).encode("utf-8")
        return ProxyResponse(
            status=status,
            headers=[("Content-Type", "application/json"), ("Cache-Control", "no-store")],
            body=body,
            decision="deny" if status in (400, 401, 403, 405) else "error",
            deny_reason=code,
        )

    def handle_request(
        self,
        *,
        method: str,
        request_path: str,
        headers: Mapping[str, str],
        body: bytes = b"",
    ) -> ProxyResponse:
        started = time.perf_counter()
        req_id = f"kh-{uuid.uuid4().hex[:12]}"
        upper_method = str(method or "GET").strip().upper()
        lowered_headers = {k.lower(): v for k, v in headers.items()}

        # 1. Authenticate opaque lease token.
        lease_token = self._extract_lease_token(headers)
        if not lease_token:
            self._audit(
                req_id=req_id,
                principal_id="anonymous",
                grant_id="",
                resource_id="",
                target_host="",
                method=upper_method,
                path_template=request_path.split("?", 1)[0],
                decision="deny",
                deny_reason="missing_lease",
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(401, "missing_lease", "Keyhole lease token required")

        try:
            lease_hash = resources.hash_lease_token(lease_token)
        except resources.ResourceValidationError:
            return self._json_error(401, "invalid_lease", "invalid Keyhole lease token")

        grant = self.store.get_resource_grant_by_lease_hash(lease_hash)
        if grant is None:
            self._audit(
                req_id=req_id,
                principal_id="anonymous",
                grant_id="",
                resource_id="",
                target_host="",
                method=upper_method,
                path_template=request_path.split("?", 1)[0],
                decision="deny",
                deny_reason="invalid_lease",
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(401, "invalid_lease", "unknown Keyhole lease token")

        principal_id = str(grant["principal_id"])
        grant_id = str(grant["grant_id"])
        resource_id = str(grant["resource_id"])

        if grant.get("status") != "active" or grant.get("revoked_at"):
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host="",
                method=upper_method,
                path_template=request_path.split("?", 1)[0],
                decision="deny",
                deny_reason="lease_revoked",
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(401, "lease_revoked", "Keyhole lease has been revoked")

        if _is_expired(grant.get("expires_at")):
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host="",
                method=upper_method,
                path_template=request_path.split("?", 1)[0],
                decision="deny",
                deny_reason="lease_expired",
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(401, "lease_expired", "Keyhole lease has expired")

        if grant.get("capability") not in ("keyhole:proxy", "proxy", "*"):
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host="",
                method=upper_method,
                path_template=request_path.split("?", 1)[0],
                decision="deny",
                deny_reason="insufficient_capability",
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(403, "insufficient_capability", "grant does not authorize Keyhole proxy access")

        budget_cap = grant.get("budget_cap_eur")
        if budget_cap is not None:
            try:
                cap_val = float(budget_cap)
                spent_val = float(grant.get("spent_eur") or 0.0)
            except (TypeError, ValueError):
                cap_val = -1.0
                spent_val = 0.0
            if not math.isfinite(cap_val) or not math.isfinite(spent_val) or spent_val >= cap_val:
                self._audit(
                    req_id=req_id,
                    principal_id=principal_id,
                    grant_id=grant_id,
                    resource_id=resource_id,
                    target_host="",
                    method=upper_method,
                    path_template=request_path.split("?", 1)[0],
                    decision="deny",
                    deny_reason="grant_budget_exhausted",
                    latency_ms=(time.perf_counter() - started) * 1000,
                )
                return self._json_error(403, "grant_budget_exhausted", "grant budget cap has been reached")

        # 2. Load and validate resource.
        resource = self.store.get_resource(resource_id)
        if resource is None or resource.get("status") != "active":
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host="",
                method=upper_method,
                path_template=request_path.split("?", 1)[0],
                decision="deny",
                deny_reason="resource_inactive",
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(403, "resource_inactive", "target resource is missing or inactive")

        if not resource.get("secret_ref"):
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host="",
                method=upper_method,
                path_template=request_path.split("?", 1)[0],
                decision="deny",
                deny_reason="no_secret_ref",
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(403, "no_secret_ref", "resource has no secret reference configured")

        # 3. Determine upstream target URL (X-Keyhole-Target header OR /svc/<resource_id>/<path>).
        target_header = (lowered_headers.get("x-keyhole-target") or "").strip()
        if target_header:
            target_url = target_header
        else:
            parsed_req = urlparse(request_path)
            svc_prefix = f"/svc/{resource_id}"
            if parsed_req.path == svc_prefix or parsed_req.path.startswith(svc_prefix + "/"):
                base_uri = str(resource.get("uri") or "").rstrip("/")
                if not base_uri:
                    self._audit(
                        req_id=req_id,
                        principal_id=principal_id,
                        grant_id=grant_id,
                        resource_id=resource_id,
                        target_host="",
                        method=upper_method,
                        path_template=parsed_req.path,
                        decision="deny",
                        deny_reason="missing_target",
                        latency_ms=(time.perf_counter() - started) * 1000,
                    )
                    return self._json_error(400, "missing_target", "resource has no pinned uri and no X-Keyhole-Target header")
                suffix = parsed_req.path[len(svc_prefix):] or "/"
                target_url = base_uri + suffix + (f"?{parsed_req.query}" if parsed_req.query else "")
            else:
                self._audit(
                    req_id=req_id,
                    principal_id=principal_id,
                    grant_id=grant_id,
                    resource_id=resource_id,
                    target_host="",
                    method=upper_method,
                    path_template=parsed_req.path,
                    decision="deny",
                    deny_reason="missing_target",
                    latency_ms=(time.perf_counter() - started) * 1000,
                )
                return self._json_error(
                    400, "missing_target", f"specify X-Keyhole-Target or call /svc/{resource_id}/<path>"
                )

        try:
            scheme, hostname, port, target_path, path_with_query = _validate_target_url(target_url)
        except ValueError as exc:
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host="",
                method=upper_method,
                path_template=request_path.split("?", 1)[0],
                decision="deny",
                deny_reason="invalid_target",
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(400, "invalid_target", str(exc))

        _, host_port = _host_key(hostname, port, scheme)

        # 4. Fail-closed host allowlist check (intersection of resource allowlist and grant allowlist).
        res_allow = _resource_allowlist(resource)
        grant_allow = {resources.normalize_host(h) for h in (grant.get("allowed_hosts") or [])}
        if not res_allow:
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="deny",
                deny_reason="empty_host_allowlist",
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(403, "empty_host_allowlist", "resource has no allowlisted upstream hosts")

        allowed_by_resource = _host_in_allowlist(hostname, port, scheme, res_allow)
        allowed_by_grant = True if not grant_allow else _host_in_allowlist(hostname, port, scheme, grant_allow)
        if not (allowed_by_resource and allowed_by_grant):
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="deny",
                deny_reason="host_not_allowlisted",
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(403, "host_not_allowlisted", f"upstream host {host_port} is not allowlisted")

        # 4b. Fail-closed TLS / resource URI scheme & port enforcement.
        scheme_violation = _validate_scheme_and_uri_constraints(
            scheme,
            hostname,
            port,
            resource,
            allow_insecure_http=self.allow_insecure_http,
        )
        if scheme_violation is not None:
            v_code, v_msg = scheme_violation
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="deny",
                deny_reason=v_code,
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(403, v_code, v_msg)

        # 5. Grant method & path restrictions.
        allowed_methods = list(grant.get("allowed_methods") or [])
        if allowed_methods and upper_method not in allowed_methods:
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="deny",
                deny_reason="method_not_allowed",
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(403, "method_not_allowed", f"HTTP method {upper_method} is not allowed by grant")

        allowed_paths = list(grant.get("allowed_paths") or [])
        if not _path_allowed(target_path, allowed_paths):
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="deny",
                deny_reason="path_not_allowed",
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(403, "path_not_allowed", f"upstream path {target_path} is not allowed by grant")

        # 6. DB-backed policy_rules check.
        decision = resources.evaluate_policy(
            self.store,
            action="keyhole:proxy",
            resource=resource,
            principal_id=principal_id,
            host=host_port,
            scheme=scheme,
            method=upper_method,
            path=target_path,
            default_allow=not self.require_explicit_policy,
        )
        if not decision.allowed:
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="deny",
                deny_reason="policy_denied",
                policy_rule_id=decision.rule_id,
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(403, "policy_denied", decision.reason)

        # 6b. Resolve the upstream once, refuse non-public addresses, and pin the connection to that address.
        try:
            pinned_ip = _pin_upstream_address(hostname, port, resource, self.host_resolver)
        except _AddressBlocked as exc:
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="deny",
                deny_reason=f"private_address_blocked: {exc}",
                policy_rule_id=decision.rule_id,
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(403, "private_address_blocked", "upstream address is not allowed for this resource")

        # 7. Resolve secret ONLY after all authorization & allowlist gates pass.
        try:
            secret = self.resolver.resolve(str(resource["secret_ref"]))
        except (SecretResolutionError, resources.ResourceValidationError) as exc:
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="error",
                deny_reason=f"secret_resolution_failed: {exc}",
                policy_rule_id=decision.rule_id,
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(502, "secret_resolution_failed", "could not resolve configured secret reference")

        redactor = SecretRedactor(secret)
        # Also scrub the caller's lease token if somehow echoed back.
        redactor.add(fleet_secrets.Secret(lease_token))

        meta_raw = resource.get("meta")
        meta: dict[str, Any] = meta_raw if isinstance(meta_raw, dict) else {}
        inject_header = str(meta.get("inject_header") or "Authorization").strip()
        inject_prefix = str(meta.get("inject_prefix") if meta.get("inject_prefix") is not None else "Bearer ")
        if any(c in inject_header for c in ("\r", "\n", "\0")) or any(c in inject_prefix for c in ("\r", "\n", "\0")):
            return self._json_error(500, "invalid_injection_config", "invalid header injection configuration")
        if not _header_value_safe(inject_prefix + secret.reveal()):
            # A secret with CR/LF/NUL or non-latin-1 text would make http.client raise with the value in its message.
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="error",
                deny_reason="secret_invalid_for_header",
                policy_rule_id=decision.rule_id,
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(502, "secret_invalid", "resolved secret cannot be sent as a header value")

        outbound_headers: dict[str, str] = {}
        for k, v in headers.items():
            kl = k.lower()
            if kl in _STRIP_REQUEST_HEADERS or kl == inject_header.lower():
                continue
            outbound_headers[k] = v
        outbound_headers["Accept-Encoding"] = "identity"
        outbound_headers[inject_header] = f"{inject_prefix}{secret.reveal()}"

        # 8. Forward request to upstream (redirects are NEVER followed by http.client).
        conn: http.client.HTTPConnection | None = None
        try:
            if scheme == "https":
                conn = http.client.HTTPSConnection(
                    hostname, port, timeout=self.upstream_timeout_s, context=self.ssl_context
                )
            else:
                conn = http.client.HTTPConnection(hostname, port, timeout=self.upstream_timeout_s)
            # Connect to the address checked above; Host header and TLS SNI/verification still use the name.
            conn._create_connection = (  # type: ignore[attr-defined]
                lambda _addr, timeout=None, source_address=None: socket.create_connection(
                    (pinned_ip, port), timeout, source_address
                )
            )
            conn.request(upper_method, path_with_query, body=body or None, headers=outbound_headers)
            resp = conn.getresponse()
            te = (resp.getheader("transfer-encoding") or "").strip().lower()
            if te and te not in ("chunked", "identity"):
                # http.client only de-chunks plain "chunked"; anything else (e.g. "gzip, chunked") would be read
                # raw to EOF and relayed still compressed, hiding the secret from redaction.
                self._audit(
                    req_id=req_id,
                    principal_id=principal_id,
                    grant_id=grant_id,
                    resource_id=resource_id,
                    target_host=host_port,
                    method=upper_method,
                    path_template=target_path,
                    decision="error",
                    deny_reason="upstream_encoding_error: unsupported transfer-encoding",
                    policy_rule_id=decision.rule_id,
                    upstream_status=resp.status,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    redactor=redactor,
                )
                return self._json_error(
                    502, "upstream_encoding_error", "upstream response encoding could not be safely decoded"
                )
            raw_body = resp.read(MAX_RESPONSE_BODY_BYTES + 1)
            if len(raw_body) > MAX_RESPONSE_BODY_BYTES:
                self._audit(
                    req_id=req_id,
                    principal_id=principal_id,
                    grant_id=grant_id,
                    resource_id=resource_id,
                    target_host=host_port,
                    method=upper_method,
                    path_template=target_path,
                    decision="error",
                    deny_reason="upstream_response_too_large",
                    policy_rule_id=decision.rule_id,
                    upstream_status=resp.status,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    redactor=redactor,
                )
                return self._json_error(502, "upstream_response_too_large", "upstream response exceeded size limit")
            resp_headers = resp.getheaders()
            encoding_headers = [hv for hk, hv in resp_headers if hk.lower() == "content-encoding"]
            stripped_encoding = False
            decoded_body = raw_body
            if upper_method != "HEAD" and encoding_headers:
                try:
                    decoded_body, stripped_encoding = _decode_response_body(
                        raw_body, encoding_headers, MAX_RESPONSE_BODY_BYTES
                    )
                except _UpstreamResponseTooLarge:
                    self._audit(
                        req_id=req_id,
                        principal_id=principal_id,
                        grant_id=grant_id,
                        resource_id=resource_id,
                        target_host=host_port,
                        method=upper_method,
                        path_template=target_path,
                        decision="error",
                        deny_reason="upstream_response_too_large",
                        policy_rule_id=decision.rule_id,
                        upstream_status=resp.status,
                        latency_ms=(time.perf_counter() - started) * 1000,
                        redactor=redactor,
                    )
                    return self._json_error(
                        502, "upstream_response_too_large", "decompressed upstream response exceeded size limit"
                    )
                except _UpstreamEncodingError as exc:
                    self._audit(
                        req_id=req_id,
                        principal_id=principal_id,
                        grant_id=grant_id,
                        resource_id=resource_id,
                        target_host=host_port,
                        method=upper_method,
                        path_template=target_path,
                        decision="error",
                        deny_reason=f"upstream_encoding_error: {exc}",
                        policy_rule_id=decision.rule_id,
                        upstream_status=resp.status,
                        latency_ms=(time.perf_counter() - started) * 1000,
                        redactor=redactor,
                    )
                    return self._json_error(
                        502, "upstream_encoding_error", "upstream response encoding could not be safely decoded"
                    )
            if _compressed_secret_inside(decoded_body, redactor):
                self._audit(
                    req_id=req_id,
                    principal_id=principal_id,
                    grant_id=grant_id,
                    resource_id=resource_id,
                    target_host=host_port,
                    method=upper_method,
                    path_template=target_path,
                    decision="error",
                    deny_reason="upstream_reflected_secret: undeclared compressed body",
                    policy_rule_id=decision.rule_id,
                    upstream_status=resp.status,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    redactor=redactor,
                )
                return self._json_error(
                    502, "upstream_reflected_secret", "upstream response carried the credential in a compressed stream"
                )
            scrubbed_body, body_redactions = redactor.scrub_bytes(decoded_body)
            total_redactions = body_redactions
            clean_headers: list[tuple[str, str]] = []
            for hk, hv in resp_headers:
                hkl = hk.lower()
                if hkl in _STRIP_RESPONSE_HEADERS or hkl == "content-length":
                    continue
                if redactor.contains(hk.encode("latin-1", "replace")):
                    # A header *name* cannot carry the redaction marker: drop the whole header.
                    total_redactions += 1
                    continue
                if stripped_encoding and hkl == "content-encoding":
                    continue
                clean_val, h_redactions = redactor.scrub_text(hv)
                total_redactions += h_redactions
                clean_headers.append((hk, clean_val))
            clean_headers.append(("X-Keyhole-Request-Id", req_id))
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="allow",
                policy_rule_id=decision.rule_id,
                upstream_status=resp.status,
                latency_ms=(time.perf_counter() - started) * 1000,
                redactions=total_redactions,
                redactor=redactor,
            )
            return ProxyResponse(
                status=resp.status,
                headers=clean_headers,
                body=scrubbed_body,
                decision="allow",
                redactions=total_redactions,
            )
        except Exception as exc:  # every failure must end in a scrubbed, generic answer
            safe_err, _ = redactor.scrub_text(f"{type(exc).__name__}: {exc}")
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="error",
                deny_reason=f"upstream_error: {safe_err[:200]}",
                policy_rule_id=decision.rule_id,
                latency_ms=(time.perf_counter() - started) * 1000,
                redactor=redactor,
            )
            # The client only learns the exception type: upstream-controlled text (a status line, a header) can carry
            # the credential in encodings no redactor recognises.
            return self._json_error(502, "upstream_error", f"upstream request failed: {type(exc).__name__}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass


def _header_value_safe(value: str) -> bool:
    if any(c in value for c in ("\r", "\n", "\0")):
        return False
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def _make_handler(proxy: KeyholeProxy) -> type[BaseHTTPRequestHandler]:
    class _KeyholeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Never emit default stderr access logs that might capture query params or tokens.
            return

        def _dispatch(self) -> None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_REQUEST_BODY_BYTES:
                res = proxy._json_error(413 if length > MAX_REQUEST_BODY_BYTES else 400, "invalid_body", "invalid Content-Length")
            else:
                body = self.rfile.read(length) if length else b""
                hdrs = {k: v for k, v in self.headers.items()}
                try:
                    res = proxy.handle_request(method=self.command, request_path=self.path, headers=hdrs, body=body)
                except Exception as exc:  # never let a traceback (and its text) reach stderr
                    logging.getLogger(__name__).warning("keyhole: request failed: %s", type(exc).__name__)
                    res = proxy._json_error(500, "internal_error", "Keyhole could not process the request")
            self.send_response(res.status)
            for k, v in res.headers:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(res.body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(res.body)

        do_GET = _dispatch
        do_POST = _dispatch
        do_PUT = _dispatch
        do_PATCH = _dispatch
        do_DELETE = _dispatch
        do_HEAD = _dispatch

    return _KeyholeHandler


class _ThreadingTCPKeyholeServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if sys.platform != "win32" and hasattr(socket, "AF_UNIX") and hasattr(socketserver, "UnixStreamServer"):
    class _ThreadingUnixKeyholeServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        allow_reuse_address = True
else:
    _ThreadingUnixKeyholeServer = None  # type: ignore[assignment,misc]


class KeyholeServer:
    """Managed Keyhole HTTP listener bound to loopback TCP (127.0.0.1) or a Unix domain socket."""

    def __init__(
        self,
        proxy: KeyholeProxy,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        unix_socket_path: Path | None = None,
    ) -> None:
        self.proxy = proxy
        self.unix_socket_path = unix_socket_path
        self.host: str = ""
        self.port: int = 0
        handler = _make_handler(proxy)
        if unix_socket_path is not None:
            if _ThreadingUnixKeyholeServer is None:
                raise OSError("AF_UNIX HTTP server is not supported on this platform")
            unix_socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(unix_socket_path.parent, 0o700)
            unix_socket_path.unlink(missing_ok=True)
            with _UMASK_LOCK:
                old_umask = os.umask(0o177)
                try:
                    self._server: Any = _ThreadingUnixKeyholeServer(str(unix_socket_path), handler)
                finally:
                    os.umask(old_umask)
            try:
                os.chmod(unix_socket_path, 0o600)
            except OSError:
                self._server.server_close()
                unix_socket_path.unlink(missing_ok=True)
                raise
        else:
            if host not in ("127.0.0.1", "::1", "localhost"):
                raise ValueError("Keyhole TCP server must bind to a loopback address only")
            self._server = _ThreadingTCPKeyholeServer((host, port), handler)
            addr = self._server.server_address
            self.host = str(addr[0])
            self.port = int(addr[1])
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        if self.unix_socket_path is not None:
            return f"http+unix://{self.unix_socket_path}"
        return f"http://{self.host}:{self.port}"

    def start(self) -> KeyholeServer:
        if self._thread is None:
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="keyhole-proxy")
            self._thread.start()
        return self

    def stop(self) -> None:
        if self._thread is not None:
            self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self.unix_socket_path is not None:
            self.unix_socket_path.unlink(missing_ok=True)

    def __enter__(self) -> KeyholeServer:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()


# ---- Opt-in lifecycle: board/app.py starts it at startup and stops it before a restart ------------------------------
# board-settings.json: "keyhole": {"enabled": false, "port": 0, "host": "127.0.0.1", "socket_path": ""}.
# Off (the default, or any setting that is not the JSON value true) opens no socket and creates no folder or file.

_active_server: KeyholeServer | None = None
_active_lock = threading.Lock()


def _keyhole_settings() -> dict[str, Any]:
    raw = config.setting("keyhole", {})
    return raw if isinstance(raw, dict) else {}


def enabled() -> bool:
    return _keyhole_settings().get("enabled") is True


def default_socket_path() -> Path:
    return config.DATA / "runtime" / "keyhole.sock"


def start_if_enabled() -> KeyholeServer | None:
    """Called once from board/app.py at startup. Does nothing (no socket, no folder) unless "keyhole.enabled" is true.
    Listens on a Unix socket (mode 0600 in a 0700 folder, <DATA>/runtime/keyhole.sock) where the platform has one, or
    on loopback TCP when "keyhole.port" is set or there is no Unix socket. A start that fails is logged, never raised."""
    global _active_server
    cfg = _keyhole_settings()
    if cfg.get("enabled") is not True:
        return None
    with _active_lock:
        if _active_server is not None:
            return _active_server
        try:
            repo = store.board_store()
            if not isinstance(repo, db.SqliteBoardStore):
                return None
            port = cfg.get("port")
            port = port if isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536 else 0
            audit = config.DATA / "runtime" / "keyhole-audit.jsonl"
            proxy = KeyholeProxy(repo, SecretResolver(), audit_log_path=audit)
            if port or _ThreadingUnixKeyholeServer is None:
                host = str(cfg.get("host") or "127.0.0.1")
                server = KeyholeServer(proxy, host=host, port=port)
            else:
                custom = str(cfg.get("socket_path") or "").strip()
                server = KeyholeServer(proxy, unix_socket_path=Path(custom) if custom else default_socket_path())
            _active_server = server.start()
        except Exception as exc:
            logging.getLogger(__name__).warning("keyhole: not started: %s: %s", type(exc).__name__, exc)
            return None
        return _active_server


def stop_active() -> None:
    """Stop the server start_if_enabled started (its socket file goes with it); a no-op when none runs."""
    global _active_server
    with _active_lock:
        server, _active_server = _active_server, None
    if server is not None:
        server.stop()


def active_server() -> KeyholeServer | None:
    with _active_lock:
        return _active_server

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
import hmac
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
from typing import Any, TypeVar
from urllib.parse import quote, quote_plus, unquote, urlparse
import uuid
import zlib

from . import config, db, fleet_secrets, openbao_vault, resources, store

REDACTED = fleet_secrets.REDACTED
DEFAULT_CACHE_TTL_S = 300.0
DEFAULT_UPSTREAM_TIMEOUT_S = 30.0
MAX_REQUEST_BODY_BYTES = 10 * 1024 * 1024
MAX_RESPONSE_BODY_BYTES = 16 * 1024 * 1024
# A run of this many consecutive secret characters in a response counts as a leak and is redacted.
PARTIAL_SECRET_MIN_CHARS = 12
# Secrets shorter than this cannot be told apart from ordinary response text, so Keyhole refuses to inject them.
MIN_SECRET_CHARS = 8
# Seconds a client connection to Keyhole may sit idle before it is closed (no slow-loris thread pile-up).
CLIENT_IDLE_TIMEOUT_S = 60.0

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
    "x-keyhole-thread",
    "x-keyhole-proof",
    "x-keyhole-target",
})
_STRIP_RESPONSE_HEADERS = _HOP_BY_HOP_HEADERS | frozenset({
    "authorization",
    "proxy-authorization",
})
# Caller headers that would let an agent pose as another client or reroute the request at the upstream, plus framing
# headers http.client recomputes from the body it actually sends.
_STRIP_REQUEST_PREFIXES = ("x-forwarded-", "proxy-")
_STRIP_REQUEST_EXTRA = frozenset({
    "content-length",
    "expect",
    "forwarded",
    "via",
    "x-real-ip",
    "x-original-url",
    "x-rewrite-url",
    "x-http-method-override",
    "x-http-method",
    "x-method-override",
})
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")
_NUMERIC_HOST_RE = re.compile(r"^(?:0x[0-9a-f]*|[0-9]+)$")
# Azure names as the portal allows them; a leading dash would be read by az as one of its own options.
_AKV_VAULT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{1,22}[A-Za-z0-9]$")
_AKV_SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,126}$")

HostResolver = Callable[[str, int], list[str]]


def _system_resolve(hostname: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    return [str(info[4][0]) for info in infos]


def _unmap(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip.sixtofour is not None:
            return ip.sixtofour
        if ip.teredo is not None:
            return ip.teredo[1]
        if ip in _NAT64_NET:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")


def _ip_literal(hostname: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(hostname.strip("[]"))
    except ValueError:
        return None


def _vet_address(
    addr: str, *, hostname: str, allow_private: bool
) -> tuple[str, str] | None:
    """Return a (code, message) denial when Keyhole must not send a credential to ``addr``, else None."""
    try:
        ip = _unmap(ipaddress.ip_address(addr.split("%", 1)[0]))
    except ValueError:
        return "ssrf_blocked_address", "upstream resolved to an unparseable address"
    if ip.is_unspecified or ip.is_multicast or ip.is_link_local or ip.is_reserved:
        # 0.0.0.0, ::, 169.254.0.0/16 (cloud instance metadata), fe80::/10, 224/4 and friends: never a credential target.
        return "ssrf_blocked_address", f"upstream {hostname} resolves to a forbidden address"
    literal = _ip_literal(hostname)
    loopback_name = hostname == "localhost" or (literal is not None and _unmap(literal).is_loopback)
    if ip.is_loopback:
        if loopback_name or allow_private:
            return None
        return "ssrf_blocked_address", f"upstream {hostname} resolves to a loopback address"
    if loopback_name:
        return "ssrf_blocked_address", f"upstream {hostname} does not resolve to a loopback address"
    if ip.is_global:
        return None
    if literal is not None or allow_private:
        # RFC 1918, 100.64.0.0/10 (Tailscale/CGNAT), fc00::/7: only an owner-allowlisted IP literal or an explicit opt-in.
        return None
    return "ssrf_blocked_address", f"upstream {hostname} resolves to a private address"


def _validate_hostname(hostname: str) -> str:
    """Accept only a DNS name of ASCII labels, a dotted-quad IPv4 or an IPv6 literal (no zone, no numeric tricks)."""
    literal = _ip_literal(hostname)
    if literal is not None:
        if "%" in hostname:
            raise ValueError("target URL host must not carry an IPv6 zone id")
        return hostname
    if ":" in hostname or "%" in hostname:
        raise ValueError("target URL host is not a valid hostname")
    if not _HOSTNAME_RE.fullmatch(hostname):
        raise ValueError("target URL host is not a valid hostname")
    if _NUMERIC_HOST_RE.fullmatch(hostname.rsplit(".", 1)[-1]):
        # 2130706433, 0x7f.1, 127.1, 0177.0.0.1: spellings getaddrinfo turns into an IP the allowlist never saw.
        raise ValueError("target URL host uses a non-canonical numeric address")
    return hostname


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


class SecretRedactor:
    """Scrubs resolved secret values (and common encodings) from text, bytes, and headers.

    Besides the exact secret it removes its JSON-escaped, URL-encoded, hex, and base64 forms (standard and URL-safe, at
    every byte alignment, so a secret embedded in a larger base64 blob is still found), and any run of at least
    ``PARTIAL_SECRET_MIN_CHARS`` consecutive characters of the secret (a truncated or sliced echo)."""

    def __init__(self, secret: fleet_secrets.Secret | None = None) -> None:
        self._variants: list[str] = []
        self._byte_variants: list[bytes] = []
        self._windows: set[str] = set()
        self._byte_windows: set[bytes] = set()
        if secret is not None:
            self.add(secret)

    def add(self, secret: fleet_secrets.Secret) -> None:
        raw = secret.reveal()
        candidates: list[str] = [raw]
        atoms: list[str] = [raw]
        if raw:
            candidates.append(json.dumps(raw)[1:-1])
            candidates.append(json.dumps(raw)[1:-1].replace("/", "\\/"))
            candidates.append(json.dumps(raw, ensure_ascii=False)[1:-1])
            candidates.append(quote(raw, safe=""))
            candidates.append(quote(raw))
            candidates.append(quote_plus(raw))
            raw_bytes = raw.encode("utf-8")
            candidates.append(raw_bytes.hex())
            candidates.append(raw_bytes.hex().upper())
            # Every byte percent-encoded (both hex cases), every character \u-escaped (valid JSON), and reversed.
            candidates.append("".join(f"%{b:02X}" for b in raw_bytes))
            candidates.append("".join(f"%{b:02x}" for b in raw_bytes))
            if all(ord(ch) < 0x10000 for ch in raw):
                candidates.append("".join(f"\\u{ord(ch):04x}" for ch in raw))
                candidates.append("".join(f"\\u{ord(ch):04X}" for ch in raw))
            candidates.append(raw[::-1])
            candidates.extend(_base64_variants(raw_bytes))
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            if isinstance(parsed, (dict, list)):
                leaves = _json_strings(parsed)
                candidates.extend(leaves)
                # A structured secret (a service-account JSON) shares boilerplate with ordinary JSON, so only its long
                # string leaves are sliced into partial-match windows, never the whole document.
                atoms = [s for s in leaves if len(s) >= 16]
        merged = {x for x in (*self._variants, *candidates) if x}
        self._variants = sorted(merged, key=len, reverse=True)
        self._byte_variants = [v.encode("utf-8") for v in self._variants]
        for atom in atoms:
            w = PARTIAL_SECRET_MIN_CHARS
            if len(atom) > w:
                self._windows.update(atom[i:i + w] for i in range(len(atom) - w + 1))
        self._byte_windows = {x.encode("utf-8") for x in self._windows}

    def scrub_text(self, text: str) -> tuple[str, int]:
        return _scrub(text, self._variants, self._windows, REDACTED)

    def scrub_bytes(self, data: bytes) -> tuple[bytes, int]:
        if not data or not self._byte_variants:
            return data, 0
        return _scrub(data, self._byte_variants, self._byte_windows, REDACTED.encode("utf-8"))

    def contains(self, data: bytes) -> bool:
        """True when ``data`` holds the secret in any form this redactor recognises."""
        return self.scrub_bytes(data)[1] > 0


_COMPRESSION_MAGIC: tuple[tuple[bytes, int], ...] = (
    (b"\x1f\x8b", 16 + zlib.MAX_WBITS),
    (b"\x78\x01", zlib.MAX_WBITS),
    (b"\x78\x5e", zlib.MAX_WBITS),
    (b"\x78\x9c", zlib.MAX_WBITS),
    (b"\x78\xda", zlib.MAX_WBITS),
)
_MAX_SNIFF_ATTEMPTS = 64
_MAX_SNIFF_BYTES = 4 * 1024 * 1024


def _inflate_candidates(data: bytes, budget: list[int]) -> list[bytes]:
    out: list[bytes] = []
    for magic, wbits in _COMPRESSION_MAGIC:
        start = data.find(magic)
        while start != -1 and budget[0] > 0:
            budget[0] -= 1
            try:
                inflated = zlib.decompressobj(wbits).decompress(data[start:], _MAX_SNIFF_BYTES)
            except zlib.error:
                inflated = b""
            if inflated:
                out.append(inflated)
            start = data.find(magic, start + 1)
    return out


def _compressed_secret_inside(body: bytes, redactor: SecretRedactor) -> bool:
    """Detect a secret hidden in a gzip / zlib stream the upstream did not declare (no Content-Encoding, or a stream
    embedded mid-body), up to two levels deep. Such a body cannot be scrubbed in place, so the caller refuses it.
    Work is bounded: at most ``_MAX_SNIFF_ATTEMPTS`` inflate attempts of ``_MAX_SNIFF_BYTES`` each."""
    budget = [_MAX_SNIFF_ATTEMPTS]
    for inflated in _inflate_candidates(body, budget):
        if redactor.contains(inflated):
            return True
        if any(redactor.contains(inner) for inner in _inflate_candidates(inflated, budget)):
            return True
    return False


def _base64_variants(raw: bytes) -> list[str]:
    """The base64 spellings of ``raw`` at each of the three byte alignments it can have inside a longer base64 stream.

    Characters that also depend on bytes before or after ``raw`` are dropped, so what remains appears verbatim in the
    encoding of any buffer that contains ``raw``."""
    out: list[str] = []
    std_full = base64.b64encode(raw).decode("ascii")
    out.extend([std_full, std_full.rstrip("=")])
    for lead in range(3):
        padded = b"\0" * lead + raw
        usable = len(padded) - (len(padded) % 3)
        if usable <= lead:
            continue
        enc = base64.b64encode(padded[:usable]).decode("ascii")
        skip = (lead * 8 + 5) // 6  # characters that carry any bit of the unknown leading bytes
        core = enc[skip:]
        if len(core) >= 8:
            out.append(core)
    urlsafe = [v.replace("+", "-").replace("/", "_") for v in out]
    return [v for v in (*out, *urlsafe) if len(v) >= 8]


_Scrubbable = TypeVar("_Scrubbable", str, bytes)


def _scrub(
    data: _Scrubbable, variants: list[_Scrubbable], windows: set[_Scrubbable], marker: _Scrubbable
) -> tuple[_Scrubbable, int]:
    count = 0
    out = data
    for variant in variants:
        hits = out.count(variant)
        if hits:
            count += hits
            out = out.replace(variant, marker)
    if not windows:
        return out, count
    spans: list[tuple[int, int]] = []
    for window in windows:
        start = out.find(window)
        while start >= 0:
            spans.append((start, start + len(window)))
            start = out.find(window, start + 1)
    if not spans:
        return out, count
    spans.sort()
    merged: list[list[int]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    pieces: list[_Scrubbable] = []
    pos = 0
    for s, e in merged:
        pieces.append(out[pos:s])
        pieces.append(marker)
        pos = e
    pieces.append(out[pos:])
    return marker[:0].join(pieces), count + len(merged)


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
    """Resolve ``akv://``, ``openbao://``, ``env://``, and ``file://`` references into ``fleet_secrets.Secret`` objects.

    ``akv://`` delegates to ``board.fleet_secrets.KeyVaultSource`` (or an injected ``VaultSource``
    factory). Live vault reads always recheck validity. Custom sources may use the RAM-only TTL cache.
    """

    def __init__(
        self,
        *,
        vault_factory: VaultFactory | None = None,
        environ: Mapping[str, str] | None = None,
        cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
        clock: Callable[[], float] = time.monotonic,
        extra_handlers: Mapping[str, SchemeHandler] | None = None,
        openbao_factory: VaultFactory | None = None,
    ) -> None:
        self._vault_factory: VaultFactory = vault_factory or (lambda vault: fleet_secrets.KeyVaultSource(vault))
        self._environ = environ
        self._openbao_factory: VaultFactory = openbao_factory or (
            lambda mount: openbao_vault.OpenBaoVaultSource.from_env(
                mount, os.environ if self._environ is None else self._environ))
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
            return self._get_akv(vault_name, secret_name)
        if scheme == "openbao":
            mount, secret_name = rest.split("/", 1)
            return self._resolve_cached(normalized, lambda: self._get_openbao(mount, secret_name))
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
        if not _AKV_VAULT_NAME_RE.fullmatch(vault_name) or not _AKV_SECRET_NAME_RE.fullmatch(secret_name):
            # A name starting with "-" would reach az (az.cmd on Windows) as an option such as --debug or --help.
            raise SecretResolutionError("akv:// secret_ref names must start with a letter or digit")
        with self._lock:
            source = self._vaults.get(vault_name)
            if source is None:
                source = self._vault_factory(vault_name)
                self._vaults[vault_name] = source
        try:
            if isinstance(source, fleet_secrets.KeyVaultSource):
                return source.get_active(secret_name)
            return self._resolve_cached(f"akv://{vault_name}/{secret_name}", lambda: source.get(secret_name))
        except fleet_secrets.FleetSecretsError as exc:
            raise SecretResolutionError(f"vault resolution failed for akv://{vault_name}/{secret_name}: {exc}") from None
        except Exception as exc:
            raise SecretResolutionError(
                f"vault resolution failed for akv://{vault_name}/{secret_name} ({type(exc).__name__})"
            ) from None

    def _get_openbao(self, mount: str, secret_name: str) -> fleet_secrets.Secret:
        ref = f"openbao://{mount}/{secret_name}"
        try:
            with self._lock:
                source = self._vaults.get(f"openbao:{mount}")
            if source is None:
                source = self._openbao_factory(mount)  # env read and validation only, no network
                with self._lock:
                    source = self._vaults.setdefault(f"openbao:{mount}", source)
            return source.get(secret_name)  # network I/O outside the lock
        except fleet_secrets.FleetSecretsError as exc:
            raise SecretResolutionError(f"vault resolution failed for {ref}: {exc}") from None
        except Exception as exc:
            raise SecretResolutionError(f"vault resolution failed for {ref} ({type(exc).__name__})") from None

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
    if "\\" in parsed.netloc or any(ord(c) < 0x21 or ord(c) > 0x7E for c in parsed.netloc):
        raise ValueError("target URL authority contains forbidden characters")
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise ValueError("target URL missing hostname")
    _validate_hostname(hostname)
    port = parsed.port
    if port == 0:
        raise ValueError("target URL port must be between 1 and 65535")
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    raw_path = parsed.path or "/"
    try:
        norm_path = resources.normalize_request_path(raw_path)
    except resources.ResourceValidationError as exc:
        raise ValueError(str(exc)) from None
    decoded_raw = unquote(raw_path)
    forward_path = f"{norm_path}/" if (decoded_raw.endswith("/") and norm_path != "/") else norm_path
    quoted_path = quote(forward_path, safe="/:@!$&'()*+,;=-._~")
    path_with_query = f"{quoted_path}?{parsed.query}" if parsed.query else quoted_path
    return scheme, hostname, port, norm_path, path_with_query


def _request_cost_eur(resource: Mapping[str, Any]) -> float | None:
    """The resource's declared flat cost per forwarded request (0.0 when unset), or None when it is malformed."""
    meta = resource.get("meta")
    raw = meta.get("cost_per_request_eur") if isinstance(meta, dict) else None
    if raw is None:
        return 0.0
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    cost = float(raw)
    return cost if math.isfinite(cost) and cost >= 0 else None


def _is_framing_or_routing_header(name: str) -> bool:
    low = name.strip().lower()
    return (
        low in _STRIP_REQUEST_HEADERS
        or low in _STRIP_REQUEST_EXTRA
        or low.startswith(_STRIP_REQUEST_PREFIXES)
        or low in ("cookie", "content-type", "content-encoding")
    )


def _header_value_ok(value: str) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return not any((ord(c) < 0x20 and c != "\t") or ord(c) == 0x7F for c in value)


def _pinned_connector(pinned_ip: str) -> Callable[..., socket.socket]:
    def connect(address: tuple[str, int], timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,  # type: ignore[attr-defined]
                source_address: Any = None, **kwargs: Any) -> socket.socket:
        return socket.create_connection((pinned_ip, address[1]), timeout, source_address, **kwargs)
    return connect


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
        allow_private_network: bool = False,
        host_resolver: HostResolver | None = None,
    ) -> None:
        self.store = store
        self.resolver = resolver or SecretResolver(cache_ttl_s=0)
        self.audit_log_path = audit_log_path
        self.upstream_timeout_s = max(0.5, float(upstream_timeout_s))
        self.ssl_context = ssl_context
        self.require_explicit_policy = require_explicit_policy
        self.allow_insecure_http = bool(allow_insecure_http)
        self.allow_private_network = bool(allow_private_network)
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

        claimed = lowered_headers.get("x-keyhole-thread")
        if claimed is not None and claimed != principal_id:
            return self._json_error(403, "thread_mismatch", "lease belongs to another thread")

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

        # A caller-supplied thread name alone cannot authenticate a copied lease.
        digest = (grant.get("meta") or {}).get("thread_proof_hash")
        if digest or str(resource.get("secret_ref") or "").startswith("akv://"):
            proof = lowered_headers.get("x-keyhole-proof", "")
            if (claimed != principal_id or not proof or not isinstance(digest, str)
                    or not hmac.compare_digest(resources.hash_lease_token(proof), digest)):
                return self._json_error(403, "thread_mismatch", "thread proof required")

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

        # 2b. Per-request cost the owner declared on the resource (meta.cost_per_request_eur). Keyhole charges it to the
        # grant and the resource itself, so budget_cap_eur and monthly_budget_eur hold without an outside recorder.
        request_cost = _request_cost_eur(resource)
        if request_cost is None:
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host="",
                method=upper_method,
                path_template=request_path.split("?", 1)[0],
                decision="error",
                deny_reason="invalid_cost_config",
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(500, "invalid_cost_config", "resource meta.cost_per_request_eur is invalid")
        if budget_cap is not None and request_cost > 0:
            try:
                over_cap = float(grant.get("spent_eur") or 0.0) + request_cost > float(budget_cap) + 1e-9
            except (TypeError, ValueError):
                over_cap = True
            if over_cap:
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
            proposed_spend_eur=request_cost,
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

        # 6b. Resolve the upstream host ONCE and vet every address (SSRF / DNS rebinding). The connection below is
        # pinned to the vetted address, so a second lookup cannot swap in another IP between check and connect.
        meta_raw = resource.get("meta")
        meta: dict[str, Any] = meta_raw if isinstance(meta_raw, dict) else {}
        allow_private = self.allow_private_network or meta.get("allow_private_network") is True
        pinned_ip = ""
        ssrf_violation: tuple[str, str] | None = None
        try:
            addrs = self.host_resolver(hostname, port)
        except (OSError, UnicodeError, ValueError):
            addrs = []
        if not addrs:
            ssrf_violation = ("upstream_unresolvable", f"upstream host {hostname} could not be resolved")
        for addr in addrs:
            ssrf_violation = ssrf_violation or _vet_address(addr, hostname=hostname, allow_private=allow_private)
        if ssrf_violation is None:
            pinned_ip = addrs[0].split("%", 1)[0]
        else:
            s_code, s_msg = ssrf_violation
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="deny",
                deny_reason=s_code,
                policy_rule_id=decision.rule_id,
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(403, s_code, s_msg)

        # 7. Resolve secret ONLY after all authorization & allowlist gates pass.
        try:
            secret = self.resolver.resolve(str(resource["secret_ref"]))
        except (SecretResolutionError, resources.ResourceValidationError):
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="error",
                deny_reason="secret_resolution_failed",
                policy_rule_id=decision.rule_id,
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(502, "secret_resolution_failed", "could not resolve configured secret reference")

        inject_header = str(meta.get("inject_header") or "Authorization").strip()
        inject_prefix = str(meta.get("inject_prefix") if meta.get("inject_prefix") is not None else "Bearer ")
        inject_value = f"{inject_prefix}{secret.reveal()}"
        config_error = ""
        if len(secret.reveal()) < MIN_SECRET_CHARS:
            config_error = "secret_too_short"
        elif not _HEADER_NAME_RE.fullmatch(inject_header) or (
            inject_header.lower() != "authorization" and _is_framing_or_routing_header(inject_header)
        ):
            config_error = "invalid_injection_config"
        elif not _header_value_ok(inject_value):
            # A CR/LF/control byte in the secret would make http.client raise an exception whose message quotes the
            # whole header value; refuse before the value ever reaches it.
            config_error = "invalid_injection_config"
        if config_error:
            self._audit(
                req_id=req_id,
                principal_id=principal_id,
                grant_id=grant_id,
                resource_id=resource_id,
                target_host=host_port,
                method=upper_method,
                path_template=target_path,
                decision="error",
                deny_reason=config_error,
                policy_rule_id=decision.rule_id,
                latency_ms=(time.perf_counter() - started) * 1000,
            )
            return self._json_error(500, config_error, "the resource's credential cannot be injected safely")

        redactor = SecretRedactor(secret)
        # Also scrub the caller's lease token if somehow echoed back.
        redactor.add(fleet_secrets.Secret(lease_token))

        outbound_headers: dict[str, str] = {}
        for k, v in headers.items():
            kl = k.strip().lower()
            if (
                kl in _STRIP_REQUEST_HEADERS
                or kl in _STRIP_REQUEST_EXTRA
                or kl.startswith(_STRIP_REQUEST_PREFIXES)
                or kl == inject_header.lower()
                or not _HEADER_NAME_RE.fullmatch(k)
                or not _header_value_ok(v)
            ):
                continue
            outbound_headers[k] = v
        outbound_headers["Accept-Encoding"] = "identity"
        outbound_headers[inject_header] = inject_value

        # 7b. Charge the declared cost atomically (grant and resource in one transaction) before anything is sent, so
        # concurrent requests can never spend past budget_cap_eur or monthly_budget_eur together.
        if request_cost > 0:
            try:
                charge_refusal = self.store.charge_resource_grant(grant_id, request_cost)
            except (OSError, ValueError) as exc:
                charge_refusal = f"budget_record_failed: {type(exc).__name__}"
            if charge_refusal:
                code = charge_refusal if charge_refusal.endswith("_exhausted") else "budget_record_failed"
                self._audit(
                    req_id=req_id,
                    principal_id=principal_id,
                    grant_id=grant_id,
                    resource_id=resource_id,
                    target_host=host_port,
                    method=upper_method,
                    path_template=target_path,
                    decision="deny" if code.endswith("_exhausted") else "error",
                    deny_reason=charge_refusal,
                    policy_rule_id=decision.rule_id,
                    latency_ms=(time.perf_counter() - started) * 1000,
                )
                if code.endswith("_exhausted"):
                    return self._json_error(403, code, "budget has been reached")
                return self._json_error(500, code, "Keyhole could not record the request's cost")

        # 8. Forward request to upstream (redirects are NEVER followed by http.client).
        conn: http.client.HTTPConnection | None = None
        try:
            if scheme == "https":
                conn = http.client.HTTPSConnection(
                    hostname, port, timeout=self.upstream_timeout_s, context=self.ssl_context
                )
            else:
                conn = http.client.HTTPConnection(hostname, port, timeout=self.upstream_timeout_s)
            # Connect to the vetted address; Host and TLS SNI/certificate checks still use the allowlisted name.
            conn._create_connection = _pinned_connector(pinned_ip)  # type: ignore[attr-defined]
            conn.request(upper_method, path_with_query, body=body or None, headers=outbound_headers)
            resp = conn.getresponse()
            transfer_codings = [
                tok.strip().lower()
                for hk, hv in resp.getheaders()
                if hk.lower() == "transfer-encoding"
                for tok in hv.split(",")
                if tok.strip()
            ]
            if any(tok not in ("chunked", "identity") for tok in transfer_codings):
                # http.client decodes only plain "chunked"; a gzip transfer-coding would pass through compressed and
                # unredacted (and its header is stripped as hop-by-hop), so fail closed instead.
                self._audit(
                    req_id=req_id,
                    principal_id=principal_id,
                    grant_id=grant_id,
                    resource_id=resource_id,
                    target_host=host_port,
                    method=upper_method,
                    path_template=target_path,
                    decision="error",
                    deny_reason="upstream_encoding_error: unsupported Transfer-Encoding",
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
                if stripped_encoding and hkl == "content-encoding":
                    continue
                _, n_redactions = redactor.scrub_text(hk)
                if n_redactions or not _HEADER_NAME_RE.fullmatch(hk):
                    total_redactions += n_redactions
                    continue
                clean_val, h_redactions = redactor.scrub_text(hv)
                total_redactions += h_redactions
                clean_headers.append((hk, " ".join(clean_val.replace("\r", " ").replace("\n", " ").split())))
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
        except Exception as exc:
            # Every failure, not only OSError/HTTPException: a ValueError or UnicodeError raised while sending must
            # never escape to socketserver, which prints the exception (and its message) to stderr.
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
            # The client learns only the exception type: upstream-controlled text (a status line, a header) can carry
            # the credential in an encoding no redactor recognises.
            return self._json_error(502, "upstream_error", f"upstream request failed: {type(exc).__name__}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass


def _make_handler(proxy: KeyholeProxy) -> type[BaseHTTPRequestHandler]:
    class _KeyholeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = CLIENT_IDLE_TIMEOUT_S

        def log_message(self, format: str, *args: Any) -> None:
            # Never emit default stderr access logs that might capture query params or tokens.
            return

        def _dispatch(self) -> None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            content_lengths = self.headers.get_all("Content-Length") or []
            if self.headers.get_all("Transfer-Encoding") or len(set(content_lengths)) > 1:
                # No chunked request bodies: unread chunk bytes would be parsed as a second, smuggled request.
                self.close_connection = True
                res = proxy._json_error(400, "invalid_body", "Transfer-Encoding and conflicting Content-Length are not supported")
            elif length < 0 or length > MAX_REQUEST_BODY_BYTES:
                self.close_connection = True
                res = proxy._json_error(413 if length > MAX_REQUEST_BODY_BYTES else 400, "invalid_body", "invalid Content-Length")
            else:
                body = self.rfile.read(length) if length else b""
                hdrs: dict[str, str] = {}
                for k, v in self.headers.items():
                    if k in hdrs:
                        # A repeated header is joined, never silently replaced by the last copy.
                        hdrs[k] = f"{hdrs[k]}, {v}"
                    else:
                        hdrs[k] = v
                try:
                    res = proxy.handle_request(method=self.command, request_path=self.path, headers=hdrs, body=body)
                except Exception as exc:
                    logging.getLogger(__name__).warning("keyhole: request failed: %s", type(exc).__name__)
                    self.close_connection = True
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


def _quiet_handle_error() -> None:
    # socketserver's default prints a full traceback (exception messages included) to stderr; log the type only.
    exc = sys.exc_info()[1]
    logging.getLogger(__name__).warning("keyhole: connection error: %s", type(exc).__name__ if exc else "unknown")


class _ThreadingTCPKeyholeServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        _quiet_handle_error()


if sys.platform != "win32" and hasattr(socket, "AF_UNIX") and hasattr(socketserver, "UnixStreamServer"):
    class _ThreadingUnixKeyholeServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        allow_reuse_address = True
        def handle_error(self, request: Any, client_address: Any) -> None:
            _quiet_handle_error()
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
            proxy = KeyholeProxy(repo, audit_log_path=audit)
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

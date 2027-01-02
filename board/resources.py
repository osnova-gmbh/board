"""SQLite-backed resources inventory, DB policy rules, and scoped resource grants.

Plaintext secrets are strictly forbidden in SQLite: resources store only typed descriptors and
validated secret-reference URIs (``akv://``, ``env://``, ``file://``, ``openbao://``), and
resource grants store only SHA-256 digests of opaque lease tokens.
"""
from __future__ import annotations

from collections.abc import Iterable
import dataclasses
import datetime
import fnmatch
import hashlib
import math
import posixpath
import re
import secrets
from typing import Any
from urllib.parse import unquote, urlparse

from . import db

RESOURCE_KINDS = frozenset({
    "git_repo",
    "cloud_account",
    "vps_node",
    "domain",
    "vault_secret",
    "queue_service",
    "api_service",
})
ENVIRONMENT_CLASSES = frozenset({"dev", "staging", "prod", "client_prod"})
RESOURCE_STATUSES = frozenset({"active", "disabled", "retired"})
POLICY_SCOPE_TYPES = frozenset({"global", "environment", "owner_scope", "repo", "batch", "principal", "resource"})
POLICY_EFFECTS = frozenset({"allow", "deny", "escalate"})
GRANT_STATUSES = frozenset({"active", "revoked", "expired"})
ALLOWED_SECRET_SCHEMES = frozenset({"akv", "env", "file", "openbao"})

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_ACTION_RE = re.compile(r"^(?:\*|[a-z][a-z0-9_:-]{0,63}(?::\*)?)$")
_AKV_VAULT_RE = re.compile(r"^[A-Za-z0-9-]{3,24}$")
_AKV_SECRET_RE = re.compile(r"^[A-Za-z0-9-]{1,127}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_OPENBAO_PATH_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+(?:#[A-Za-z0-9_.-]+)?$")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62})(?:\.[a-z0-9](?:[a-z0-9-]{0,62}))*$")
_IPV4_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")
_HTTP_METHOD_RE = re.compile(r"^[A-Z]{3,16}$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")

_FORBIDDEN_META_KEYS = frozenset({
    "password",
    "passwd",
    "secret",
    "secret_value",
    "plaintext_secret",
    "token",
    "access_token",
    "refresh_token",
    "oauth_token",
    "api_key",
    "apikey",
    "private_key",
    "client_secret",
    "authorization",
    "bearer",
    "lease_token",
})
_RAW_SECRET_PATTERNS = (
    re.compile(r"(?:^|\s)(?:Bearer|Basic)\s+[A-Za-z0-9._+/=-]{8,}", re.I),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----"),
)

_SCOPE_SPECIFICITY = {
    "global": 0,
    "environment": 1,
    "owner_scope": 2,
    "repo": 3,
    "batch": 3,
    "principal": 4,
    "resource": 5,
}


class ResourceValidationError(ValueError):
    """Raised when a resource, policy rule, secret reference, or grant fails validation.

    Error messages must never echo rejected secret values.
    """


def hash_lease_token(token: str) -> str:
    """Return the SHA-256 hex digest of an opaque Keyhole lease token."""
    raw = str(token or "").strip()
    if not raw:
        raise ResourceValidationError("lease token is empty")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _looks_like_raw_secret(value: str) -> bool:
    return any(p.search(value) for p in _RAW_SECRET_PATTERNS)


def validate_secret_ref(ref: str) -> str:
    """Validate a secret locator URI; reject plaintext secrets and unsupported schemes."""
    text = str(ref or "").strip()
    if not text:
        return ""
    if any(ch in text for ch in ("\r", "\n", "\0")):
        raise ResourceValidationError("secret_ref contains control characters")
    if "://" not in text:
        raise ResourceValidationError(
            "secret_ref must be a URI using akv://, env://, file://, or openbao:// (plaintext secrets are forbidden)"
        )
    scheme, rest = text.split("://", 1)
    scheme_low = scheme.lower()
    if scheme_low not in ALLOWED_SECRET_SCHEMES:
        raise ResourceValidationError(
            f"unsupported secret_ref scheme {scheme_low!r}; allowed: {', '.join(sorted(ALLOWED_SECRET_SCHEMES))}"
        )
    if _looks_like_raw_secret(text):
        raise ResourceValidationError("secret_ref appears to contain a raw secret value")
    if scheme_low == "akv":
        parts = rest.split("/")
        if len(parts) != 2 or not _AKV_VAULT_RE.fullmatch(parts[0]) or not _AKV_SECRET_RE.fullmatch(parts[1]):
            raise ResourceValidationError("akv:// secret_ref must match akv://<vault-name>/<secret-name>")
        return f"akv://{parts[0]}/{parts[1]}"
    if scheme_low == "env":
        if not _ENV_NAME_RE.fullmatch(rest):
            raise ResourceValidationError("env:// secret_ref must match env://<ENV_VAR_NAME>")
        return f"env://{rest}"
    if scheme_low == "file":
        if not rest or ".." in rest.replace("\\", "/").split("/"):
            raise ResourceValidationError("file:// secret_ref must be an absolute path without '..' segments")
        is_abs = rest.startswith("/") or bool(re.match(r"^[A-Za-z]:[\\/]", rest))
        if not is_abs:
            raise ResourceValidationError("file:// secret_ref must point to an absolute file path")
        return f"file://{rest}"
    if scheme_low == "openbao":
        if not _OPENBAO_PATH_RE.fullmatch(rest) or ".." in rest.split("/"):
            raise ResourceValidationError("openbao:// secret_ref must match openbao://<mount>/<secret-path>[#<field>]")
        return f"openbao://{rest}"
    raise ResourceValidationError("invalid secret_ref")


def normalize_host(raw: str) -> str:
    """Normalize an allowlisted host or host:port entry, rejecting wildcards, paths, or userinfo."""
    text = str(raw or "").strip().lower().rstrip(".")
    if not text:
        raise ResourceValidationError("host must not be empty")
    if any(ch in text for ch in ("*", "/", "\\", "@", "?", "#", " ", "\t", "\r", "\n", "\0")):
        raise ResourceValidationError(f"invalid allowlisted host: {raw!r}")
    parsed = urlparse(f"http://{text}")
    if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise ResourceValidationError(f"invalid allowlisted host: {raw!r}")
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ResourceValidationError(f"invalid port in host: {raw!r}") from exc
    if not host:
        raise ResourceValidationError(f"invalid allowlisted host: {raw!r}")
    if host != "localhost" and not _HOST_LABEL_RE.fullmatch(host) and not _IPV4_RE.fullmatch(host) and ":" not in host:
        raise ResourceValidationError(f"invalid allowlisted host: {raw!r}")
    if _IPV4_RE.fullmatch(host):
        octets = [int(x) for x in host.split(".")]
        if any(o > 255 for o in octets):
            raise ResourceValidationError(f"invalid IPv4 host: {raw!r}")
    host_fmt = f"[{host}]" if ":" in host else host
    return f"{host_fmt}:{port}" if port is not None else host_fmt


def _split_host_port(normalized_host: str) -> tuple[str, int | None]:
    """Split a normalized host or host:port into ``(host_fmt, port_or_none)``."""
    parsed = urlparse(f"http://{normalized_host}")
    host = (parsed.hostname or "").lower().rstrip(".")
    host_fmt = f"[{host}]" if ":" in host else host
    return host_fmt, parsed.port


def host_matches_allowlist(
    host: str,
    allowlist: Iterable[str],
    *,
    scheme: str | None = None,
) -> bool:
    """Match a target host (with optional :port) against normalized host/host:port entries.

    Bare hostnames in ``allowlist`` match the same host with its default port (443 for https,
    80 for http, or 443/80 when ``scheme`` is unspecified) as well as a bare target host.
    """
    try:
        t_host, t_port = _split_host_port(normalize_host(host))
    except ResourceValidationError:
        return False
    sch = (scheme or "").strip().lower()
    if sch == "https":
        default_ports: tuple[int, ...] = (443,)
    elif sch == "http":
        default_ports = (80,)
    else:
        default_ports = (443, 80)
    for raw_entry in allowlist:
        try:
            e_host, e_port = _split_host_port(normalize_host(str(raw_entry)))
        except ResourceValidationError:
            continue
        if e_host != t_host:
            continue
        if e_port == t_port:
            return True
        if e_port is None and (t_port is None or t_port in default_ports):
            return True
        if t_port is None and e_port in default_ports:
            return True
    return False


def normalize_host_list(values: Any) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, (list, tuple, set)):
        raise ResourceValidationError("allowed_hosts must be a list of hostnames")
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        h = normalize_host(str(item))
        if h not in seen:
            seen.add(h)
            out.append(h)
    return out


def normalize_method_list(values: Any) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, (list, tuple, set)):
        raise ResourceValidationError("allowed_methods must be a list of HTTP methods")
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        m = str(item or "").strip().upper()
        if not _HTTP_METHOD_RE.fullmatch(m):
            raise ResourceValidationError(f"invalid HTTP method: {item!r}")
        if m not in seen:
            seen.add(m)
            out.append(m)
    return out


def _strip_path_params(path: str) -> str:
    """Strip RFC 3986 path parameters (``;...``) from every path segment."""
    return "/".join(seg.split(";", 1)[0] for seg in path.split("/"))


def normalize_request_path(path: str) -> str:
    """Decode and canonicalize an HTTP request path, stripping RFC 3986 segment parameters
    and rejecting traversal, backslashes, and control bytes."""
    raw = str(path or "/")
    if any(c in raw for c in ("\r", "\n", "\0", "\\")):
        raise ResourceValidationError("path contains forbidden control or backslash characters")
    if ".." in _strip_path_params(raw).split("/"):
        raise ResourceValidationError("path contains forbidden traversal segments")
    decoded = unquote(raw)
    if any(c in decoded for c in ("\r", "\n", "\0", "\\")):
        raise ResourceValidationError("path contains forbidden control or backslash characters")
    stripped = _strip_path_params(decoded)
    if ".." in stripped.split("/"):
        raise ResourceValidationError("path contains forbidden traversal segments")
    # Reject multi-encoded traversal, backslash, or control-byte smuggling as well.
    probe = decoded
    for _ in range(3):
        nxt = unquote(probe)
        if nxt == probe:
            break
        probe = nxt
        if any(c in probe for c in ("\r", "\n", "\0", "\\")) or ".." in _strip_path_params(probe).split("/"):
            raise ResourceValidationError("path contains forbidden encoded traversal segments")
    norm = posixpath.normpath(stripped or "/")
    while norm.startswith("//"):
        norm = norm[1:]
    if not norm.startswith("/"):
        norm = "/" + norm
    return norm


def normalize_path_list(values: Any) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, (list, tuple, set)):
        raise ResourceValidationError("allowed_paths must be a list of path patterns")
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        p = str(item or "").strip()
        if not p.startswith("/") or any(c in p for c in ("\r", "\n", "\0")) or ".." in p.split("/"):
            raise ResourceValidationError(f"invalid allowed path pattern: {item!r}")
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _validate_meta(obj: Any, *, depth: int = 0) -> None:
    if depth > 6:
        raise ResourceValidationError("meta nesting exceeds maximum depth")
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = str(k)
            if key.strip().lower() in _FORBIDDEN_META_KEYS:
                raise ResourceValidationError(
                    f"forbidden secret-bearing metadata key {key!r}; store a secret_ref URI instead"
                )
            if key == "inject_header" and v:
                if not isinstance(v, str) or not _HEADER_NAME_RE.fullmatch(v.strip()):
                    raise ResourceValidationError("meta.inject_header must be a valid HTTP header name")
            if key == "cost_per_request_eur" and depth == 0 and v is not None:
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
                    raise ResourceValidationError("meta.cost_per_request_eur must be a finite non-negative number")
            if key == "inject_prefix" and v is not None:
                if not isinstance(v, str) or any(c in v for c in ("\r", "\n", "\0")) or len(v) > 32:
                    raise ResourceValidationError("meta.inject_prefix must be a short single-line string")
            _validate_meta(v, depth=depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _validate_meta(item, depth=depth + 1)
    elif isinstance(obj, str):
        if _looks_like_raw_secret(obj):
            raise ResourceValidationError("meta contains a value that looks like a plaintext secret")


def _validate_budget(value: Any, field: str, *, allow_none: bool) -> float | None:
    if value is None or value == "":
        if allow_none:
            return None
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResourceValidationError(f"{field} must be a number")
    num = float(value)
    if not math.isfinite(num) or num < 0:
        raise ResourceValidationError(f"{field} must be a finite non-negative number")
    return round(num, 4)


def validate_resource_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ResourceValidationError("resource payload must be a JSON object")
    rid = str(payload.get("resource_id") or "").strip()
    if not _ID_RE.fullmatch(rid):
        raise ResourceValidationError(f"invalid resource_id: {rid!r}")
    kind = str(payload.get("kind") or "").strip().lower()
    if kind not in RESOURCE_KINDS:
        raise ResourceValidationError(f"invalid resource kind {kind!r}; expected one of {sorted(RESOURCE_KINDS)}")
    name = str(payload.get("name") or "").strip()
    if not name or len(name) > 200 or any(c in name for c in ("\r", "\n", "\0")):
        raise ResourceValidationError("resource name must be a non-empty single-line string up to 200 chars")
    uri = str(payload.get("uri") or "").strip()
    if len(uri) > 512 or any(c in uri for c in ("\r", "\n", "\0")):
        raise ResourceValidationError("resource uri is invalid")
    if uri and _looks_like_raw_secret(uri):
        raise ResourceValidationError("resource uri must not contain plaintext credentials")
    if "://" in uri:
        parsed_uri = urlparse(uri)
        if parsed_uri.username or parsed_uri.password:
            raise ResourceValidationError("resource uri must not embed username/password credentials")
    owner_scope = str(payload.get("owner_scope") or "internal").strip()
    if not owner_scope or len(owner_scope) > 128 or any(c in owner_scope for c in ("\r", "\n", "\0")):
        raise ResourceValidationError("invalid owner_scope")
    env_class = str(payload.get("environment_class") or "dev").strip().lower()
    if env_class not in ENVIRONMENT_CLASSES:
        raise ResourceValidationError(
            f"invalid environment_class {env_class!r}; expected one of {sorted(ENVIRONMENT_CLASSES)}"
        )
    policy_profile_id = str(payload.get("policy_profile_id") or "").strip()
    if policy_profile_id and not _ID_RE.fullmatch(policy_profile_id):
        raise ResourceValidationError(f"invalid policy_profile_id: {policy_profile_id!r}")
    secret_ref = validate_secret_ref(str(payload.get("secret_ref") or ""))
    monthly_budget = _validate_budget(payload.get("monthly_budget_eur"), "monthly_budget_eur", allow_none=True)
    current_spend = _validate_budget(payload.get("current_spend_eur", 0.0), "current_spend_eur", allow_none=False)
    allowed_hosts = normalize_host_list(payload.get("allowed_hosts"))
    meta = payload.get("meta") if payload.get("meta") is not None else {}
    if not isinstance(meta, dict):
        raise ResourceValidationError("meta must be a JSON object")
    _validate_meta(meta)
    status = str(payload.get("status") or "active").strip().lower()
    if status not in RESOURCE_STATUSES:
        raise ResourceValidationError(f"invalid resource status {status!r}")
    return {
        "resource_id": rid,
        "kind": kind,
        "name": name,
        "uri": uri,
        "owner_scope": owner_scope,
        "environment_class": env_class,
        "policy_profile_id": policy_profile_id,
        "secret_ref": secret_ref,
        "monthly_budget_eur": monthly_budget,
        "current_spend_eur": float(current_spend or 0.0),
        "allowed_hosts": allowed_hosts,
        "meta": meta,
        "status": status,
    }


def sanitize_resource(row: dict[str, Any]) -> dict[str, Any]:
    """Return a safe public view of a resource (locator URI only, never raw secret material)."""
    return {
        "resource_id": row["resource_id"],
        "kind": row["kind"],
        "name": row["name"],
        "uri": row["uri"],
        "owner_scope": row["owner_scope"],
        "environment_class": row["environment_class"],
        "policy_profile_id": row["policy_profile_id"],
        "secret_ref": row["secret_ref"],
        "has_secret_ref": bool(row.get("secret_ref")),
        "monthly_budget_eur": row["monthly_budget_eur"],
        "current_spend_eur": row["current_spend_eur"],
        "allowed_hosts": list(row.get("allowed_hosts") or []),
        "meta": dict(row.get("meta") or {}),
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def sanitize_grant(row: dict[str, Any]) -> dict[str, Any]:
    """Return a safe public view of a resource grant (omits lease_token_hash)."""
    return {
        "grant_id": row["grant_id"],
        "principal_id": row["principal_id"],
        "resource_id": row["resource_id"],
        "capability": row["capability"],
        "has_lease": bool(row.get("lease_token_hash")),
        "allowed_hosts": list(row.get("allowed_hosts") or []),
        "allowed_methods": list(row.get("allowed_methods") or []),
        "allowed_paths": list(row.get("allowed_paths") or []),
        "budget_cap_eur": row["budget_cap_eur"],
        "spent_eur": row["spent_eur"],
        "status": row["status"],
        "expires_at": row["expires_at"],
        "revoked_at": row["revoked_at"],
        "meta": dict(row.get("meta") or {}),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def validate_policy_rule_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ResourceValidationError("policy rule payload must be a JSON object")
    rule_id = str(payload.get("rule_id") or "").strip()
    if not _ID_RE.fullmatch(rule_id):
        raise ResourceValidationError(f"invalid rule_id: {rule_id!r}")
    name = str(payload.get("name") or "").strip()
    if not name or len(name) > 200 or any(c in name for c in ("\r", "\n", "\0")):
        raise ResourceValidationError("policy rule name must be a non-empty single-line string")
    scope_type = str(payload.get("scope_type") or "global").strip().lower()
    if scope_type not in POLICY_SCOPE_TYPES:
        raise ResourceValidationError(f"invalid scope_type {scope_type!r}")
    scope_value = str(payload.get("scope_value") or "*").strip()
    if not scope_value or len(scope_value) > 200 or any(c in scope_value for c in ("\r", "\n", "\0")):
        raise ResourceValidationError("invalid scope_value")
    resource_id = str(payload.get("resource_id") or "").strip()
    if resource_id and not _ID_RE.fullmatch(resource_id):
        raise ResourceValidationError(f"invalid resource_id: {resource_id!r}")
    action = str(payload.get("action") or "").strip().lower()
    if not _ACTION_RE.fullmatch(action):
        raise ResourceValidationError(f"invalid policy action: {action!r}")
    effect = str(payload.get("effect") or "").strip().lower()
    if effect not in POLICY_EFFECTS:
        raise ResourceValidationError(f"invalid policy effect {effect!r}; expected allow, deny, or escalate")
    priority_raw = payload.get("priority", 100)
    if isinstance(priority_raw, bool) or not isinstance(priority_raw, int) or not (0 <= priority_raw <= 10000):
        raise ResourceValidationError("priority must be an integer between 0 and 10000")
    conditions = payload.get("conditions") if payload.get("conditions") is not None else {}
    if not isinstance(conditions, dict):
        raise ResourceValidationError("conditions must be a JSON object")
    _validate_meta(conditions)
    clean_conditions: dict[str, Any] = dict(conditions)
    if "allowed_hosts" in clean_conditions:
        clean_conditions["allowed_hosts"] = normalize_host_list(clean_conditions["allowed_hosts"])
    if "allowed_methods" in clean_conditions:
        clean_conditions["allowed_methods"] = normalize_method_list(clean_conditions["allowed_methods"])
    if "allowed_paths" in clean_conditions:
        clean_conditions["allowed_paths"] = normalize_path_list(clean_conditions["allowed_paths"])
    if "max_budget_eur" in clean_conditions and clean_conditions["max_budget_eur"] is not None:
        clean_conditions["max_budget_eur"] = _validate_budget(
            clean_conditions["max_budget_eur"], "conditions.max_budget_eur", allow_none=False
        )
    if "max_spend_eur" in clean_conditions and clean_conditions["max_spend_eur"] is not None:
        clean_conditions["max_spend_eur"] = _validate_budget(
            clean_conditions["max_spend_eur"], "conditions.max_spend_eur", allow_none=False
        )
    enabled = bool(payload.get("enabled", True))
    created_by = str(payload.get("created_by") or "user").strip()[:100] or "user"
    return {
        "rule_id": rule_id,
        "name": name,
        "scope_type": scope_type,
        "scope_value": scope_value,
        "resource_id": resource_id,
        "action": action,
        "effect": effect,
        "priority": priority_raw,
        "conditions": clean_conditions,
        "enabled": enabled,
        "created_by": created_by,
    }


def upsert_resource(store: db.SqliteBoardStore, payload: dict[str, Any]) -> dict[str, Any]:
    validated = validate_resource_payload(payload)
    return sanitize_resource(store.upsert_resource(validated))


def get_resource(store: db.SqliteBoardStore, resource_id: str) -> dict[str, Any] | None:
    row = store.get_resource(resource_id)
    return sanitize_resource(row) if row is not None else None


def list_resources(
    store: db.SqliteBoardStore,
    *,
    kind: str = "",
    environment_class: str = "",
    owner_scope: str = "",
    status: str = "",
) -> list[dict[str, Any]]:
    return [
        sanitize_resource(r)
        for r in store.list_resources(
            kind=kind,
            environment_class=environment_class,
            owner_scope=owner_scope,
            status=status,
        )
    ]


def delete_resource(store: db.SqliteBoardStore, resource_id: str) -> bool:
    return store.delete_resource(resource_id)


def upsert_policy_rule(store: db.SqliteBoardStore, payload: dict[str, Any]) -> dict[str, Any]:
    validated = validate_policy_rule_payload(payload)
    return store.upsert_policy_rule(validated)


def get_policy_rule(store: db.SqliteBoardStore, rule_id: str) -> dict[str, Any] | None:
    return store.get_policy_rule(rule_id)


def list_policy_rules(
    store: db.SqliteBoardStore,
    *,
    scope_type: str = "",
    resource_id: str = "",
    action: str = "",
    enabled_only: bool = False,
) -> list[dict[str, Any]]:
    return store.list_policy_rules(
        scope_type=scope_type,
        resource_id=resource_id,
        action=action,
        enabled_only=enabled_only,
    )


def delete_policy_rule(store: db.SqliteBoardStore, rule_id: str) -> bool:
    return store.delete_policy_rule(rule_id)


def issue_grant(
    store: db.SqliteBoardStore,
    *,
    principal_id: str,
    resource_id: str,
    capability: str = "keyhole:proxy",
    grant_id: str = "",
    allowed_hosts: list[str] | None = None,
    allowed_methods: list[str] | None = None,
    allowed_paths: list[str] | None = None,
    budget_cap_eur: float | None = None,
    expires_at: str | None = None,
    ttl_seconds: int | None = None,
    meta: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """Issue a scoped resource grant with an opaque Keyhole lease token.

    Vault grants include a one-time thread_proof in the returned grant. Only digests persist.
    """
    pid = str(principal_id or "").strip()
    if not _ID_RE.fullmatch(pid):
        raise ResourceValidationError(f"invalid principal_id: {pid!r}")
    rid = str(resource_id or "").strip()
    if not _ID_RE.fullmatch(rid):
        raise ResourceValidationError(f"invalid resource_id: {rid!r}")
    resource = store.get_resource(rid)
    if resource is None:
        raise ResourceValidationError(f"unknown resource_id: {rid!r}")
    cap = str(capability or "").strip().lower()
    if not _ACTION_RE.fullmatch(cap):
        raise ResourceValidationError(f"invalid capability: {cap!r}")
    gid = str(grant_id or f"grant-{secrets.token_hex(8)}").strip()
    if not _ID_RE.fullmatch(gid):
        raise ResourceValidationError(f"invalid grant_id: {gid!r}")
    hosts = normalize_host_list(allowed_hosts)
    methods = normalize_method_list(allowed_methods)
    paths = normalize_path_list(allowed_paths)
    cap_eur = _validate_budget(budget_cap_eur, "budget_cap_eur", allow_none=True)
    clean_meta = dict(meta or {})
    _validate_meta(clean_meta)
    exp: str | None = None
    if expires_at:
        exp = db.parse_strict_utc(expires_at)
    elif ttl_seconds is not None:
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
            raise ResourceValidationError("ttl_seconds must be a positive integer")
        exp = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=ttl_seconds)).isoformat().replace(
            "+00:00", "Z"
        )
    # Distribute the independent proof only to the assigned worker. Never persist its value.
    clean_meta.pop("thread_proof_hash", None)
    proof = ""
    if str(resource.get("secret_ref") or "").startswith("akv://"):
        proof = secrets.token_urlsafe(32)
        clean_meta["thread_proof_hash"] = hash_lease_token(proof)
    lease_token = "kh_" + secrets.token_urlsafe(32)
    stored = store.upsert_resource_grant({
        "grant_id": gid,
        "principal_id": pid,
        "resource_id": rid,
        "capability": cap,
        "lease_token_hash": hash_lease_token(lease_token),
        "allowed_hosts": hosts,
        "allowed_methods": methods,
        "allowed_paths": paths,
        "budget_cap_eur": cap_eur,
        "spent_eur": 0.0,
        "status": "active",
        "expires_at": exp,
        "revoked_at": None,
        "meta": clean_meta,
    })
    issued = sanitize_grant(stored)
    if proof:
        issued["thread_proof"] = proof
    return issued, lease_token


def revoke_grant(store: db.SqliteBoardStore, grant_id: str) -> bool:
    return store.revoke_resource_grant(grant_id)


def list_grants(
    store: db.SqliteBoardStore,
    *,
    principal_id: str = "",
    resource_id: str = "",
    active_only: bool = False,
) -> list[dict[str, Any]]:
    return [
        sanitize_grant(g)
        for g in store.list_resource_grants(
            principal_id=principal_id,
            resource_id=resource_id,
            active_only=active_only,
        )
    ]


@dataclasses.dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    effect: str
    rule_id: str
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "effect": self.effect,
            "rule_id": self.rule_id,
            "reason": self.reason,
        }


def _action_matches(rule_action: str, action: str) -> bool:
    if rule_action == "*" or rule_action == action:
        return True
    if rule_action.endswith(":*"):
        return action.startswith(rule_action[:-1])
    return False


def _path_matches_patterns(path: str, patterns: list[str]) -> bool:
    try:
        norm = normalize_request_path(path or "/")
    except ResourceValidationError:
        return False
    for pat in patterns:
        if pat == "*" or pat == "/*":
            return True
        if fnmatch.fnmatchcase(norm, pat):  # never case-folded (fnmatch.fnmatch folds case on Windows)
            return True
        if pat.endswith("/*") and (norm == pat[:-2] or norm.startswith(pat[:-1])):
            return True
    return False


def _rule_matches(
    rule: dict[str, Any],
    *,
    action: str,
    resource: dict[str, Any] | None,
    principal_id: str,
    environment_class: str,
    owner_scope: str,
    repo: str,
    batch: str,
    host: str,
    scheme: str = "",
    method: str,
    path: str,
    proposed_spend_eur: float,
) -> bool:
    if not rule.get("enabled", True):
        return False
    if not _action_matches(str(rule["action"]), action):
        return False
    rid = str(rule.get("resource_id") or "")
    if rid and (resource is None or resource.get("resource_id") != rid):
        return False
    scope_type = str(rule["scope_type"])
    scope_value = str(rule["scope_value"])
    if scope_type == "global":
        if scope_value not in ("*", "global"):
            return False
    elif scope_type == "environment":
        if scope_value != "*" and scope_value != environment_class:
            return False
    elif scope_type == "owner_scope":
        if scope_value != "*" and scope_value != owner_scope:
            return False
    elif scope_type == "repo":
        if scope_value != "*" and scope_value != repo:
            return False
    elif scope_type == "batch":
        if scope_value != "*" and scope_value != batch:
            return False
    elif scope_type == "principal":
        if scope_value != "*" and scope_value != principal_id:
            return False
    elif scope_type == "resource":
        if scope_value != "*" and (resource is None or resource.get("resource_id") != scope_value):
            return False
    conditions = rule.get("conditions") or {}
    if isinstance(conditions, dict):
        envs = conditions.get("environments")
        if isinstance(envs, list) and envs and (not environment_class or environment_class not in envs):
            return False
        hosts = conditions.get("allowed_hosts")
        if isinstance(hosts, list) and hosts and (not host or not host_matches_allowlist(host, hosts, scheme=scheme or None)):
            return False
        methods = conditions.get("allowed_methods")
        if isinstance(methods, list) and methods and (not method or method.upper() not in methods):
            return False
        paths = conditions.get("allowed_paths")
        if isinstance(paths, list) and paths and (not path or not _path_matches_patterns(path, paths)):
            return False
        max_spend = conditions.get("max_spend_eur")
        if max_spend is not None and proposed_spend_eur > float(max_spend):
            return False
        max_budget = conditions.get("max_budget_eur")
        if max_budget is not None:
            current = float(resource.get("current_spend_eur") or 0.0) if resource else 0.0
            if current + proposed_spend_eur > float(max_budget):
                return False
    return True


def evaluate_policy(
    store: db.SqliteBoardStore,
    *,
    action: str,
    resource: dict[str, Any] | None = None,
    principal_id: str = "",
    environment_class: str = "",
    owner_scope: str = "",
    repo: str = "",
    batch: str = "",
    host: str = "",
    scheme: str = "",
    method: str = "",
    path: str = "",
    proposed_spend_eur: float = 0.0,
    default_allow: bool = False,
) -> PolicyDecision:
    """Evaluate DB-backed policy_rules with deny-takes-precedence and resource budget guardrails."""
    act = str(action or "").strip().lower()
    env = environment_class or (str(resource.get("environment_class") or "") if resource else "")
    owner = owner_scope or (str(resource.get("owner_scope") or "") if resource else "")
    norm_host = normalize_host(host) if host else ""
    norm_path = ""
    if path:
        try:
            norm_path = normalize_request_path(path)
        except ResourceValidationError as exc:
            return PolicyDecision(
                allowed=False,
                effect="deny",
                rule_id="invalid_path",
                reason=str(exc),
            )
    spend = float(proposed_spend_eur or 0.0)

    if resource is not None and resource.get("monthly_budget_eur") is not None:
        budget = float(resource["monthly_budget_eur"])
        current = float(resource.get("current_spend_eur") or 0.0)
        if current + spend > budget + 1e-9:
            return PolicyDecision(
                allowed=False,
                effect="deny",
                rule_id="budget_guardrail",
                reason=f"projected spend {current + spend:.2f} EUR exceeds monthly budget {budget:.2f} EUR",
            )

    rules = store.list_policy_rules(enabled_only=True)
    matched = [
        r
        for r in rules
        if _rule_matches(
            r,
            action=act,
            resource=resource,
            principal_id=principal_id,
            environment_class=env,
            owner_scope=owner,
            repo=repo,
            batch=batch,
            host=norm_host,
            scheme=scheme,
            method=method,
            path=norm_path,
            proposed_spend_eur=spend,
        )
    ]
    matched.sort(key=lambda r: (-_SCOPE_SPECIFICITY.get(str(r["scope_type"]), 0), int(r["priority"]), str(r["rule_id"])))

    # Deny always takes precedence over allow/escalate.
    for r in matched:
        if r["effect"] == "deny":
            return PolicyDecision(
                allowed=False,
                effect="deny",
                rule_id=str(r["rule_id"]),
                reason=f"denied by policy rule {r['rule_id']} ({r['name']})",
            )
    for r in matched:
        if r["effect"] == "escalate":
            return PolicyDecision(
                allowed=False,
                effect="escalate",
                rule_id=str(r["rule_id"]),
                reason=f"escalated by policy rule {r['rule_id']} ({r['name']})",
            )
    for r in matched:
        if r["effect"] == "allow":
            return PolicyDecision(
                allowed=True,
                effect="allow",
                rule_id=str(r["rule_id"]),
                reason=f"allowed by policy rule {r['rule_id']} ({r['name']})",
            )

    if default_allow:
        return PolicyDecision(
            allowed=True,
            effect="allow",
            rule_id="",
            reason="permitted by active grant (no blocking policy rule)",
        )
    return PolicyDecision(
        allowed=False,
        effect="deny",
        rule_id="",
        reason="no matching allow policy rule (default deny)",
    )

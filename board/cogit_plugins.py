"""Native bridge for ``cogit.plugins`` packages: external ingress (mail, issues, chat) as fenced Board events.

An installed package that declares ``[project.entry-points."cogit.plugins"]`` is discovered through
``importlib.metadata`` and wrapped in :class:`CogitBoardPluginAdapter`, a regular Board plugin (Plugin Host v2).
Board never depends on the cogit packages: every shape (manifest, ``SecretRef``, ``IngressEvent``, poll result) is
duck-typed, and with no such package installed discovery simply finds nothing.

Safety rules of the bridge:
- Discovery instantiates a factory and reads its manifest only: no ``configure()``, no network, disabled by default.
- Writes stay off unless settings carry ``allow_writes: true`` AND a non-empty ``write_approval_ref`` (fail closed).
- Secrets are resolved on demand by :class:`BoardCredentialProvider` from references the user configured; raw values
  are never written to ``board-settings.json`` or ``data.json`` and never logged.
- Every ingested item is marked ``tainted`` and reaches Board / ORCH only inside a ``board.fence`` block.
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import importlib
import importlib.metadata
import json
import os
import pathlib
import re
import stat
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any

from . import config, events, fence
from .plugins import BasePlugin, BoardPlugin, PluginContext, PluginManifest, valid_plugin_id

COGIT_ENTRY_POINT_GROUP = "cogit.plugins"
MAX_WEBHOOK_BODY_BYTES = 1_048_576
MAX_DEDUPE_KEYS = 500
MAX_RECENT_EVENTS = 100
MAX_EVENT_BODY_CHARS = 2000
MAX_FIELD_CHARS = 500
DEFAULT_POLL_LIMIT = 50
MAX_POLL_LIMIT = 500
EVENT_LEVELS = frozenset({"now", "soon", "quiet"})
SOURCE = "cogit-plugin"
SECRET_SCHEMES = frozenset({"akv", "env", "file", "runtime_secret", "keyhole"})
_SCHEME_RE = re.compile(r"^([a-z][a-z0-9_]*)://(.*)$", re.S)
_ID_CLEAN_RE = re.compile(r"[^a-z0-9_-]+")
_STR_FIELDS = ("id", "event_id", "source", "kind", "type", "channel", "thread_id", "author", "sender", "subject",
               "title", "url", "received_at", "occurred_at", "trust_level", "dedupe_key")


class CredentialError(PermissionError):
    """A secret reference that Board refuses or cannot resolve (the message never holds the value)."""


@dataclasses.dataclass(frozen=True)
class SecretRef:
    """Duck-typed stand-in for ``cogit_plugin_protocol.SecretRef`` when that package is not installed."""

    scheme: str
    ref: str

    def __repr__(self) -> str:
        return f"SecretRef(scheme={self.scheme!r}, ref={self.ref!r})"


# Board host envelope keys: never forwarded to a connector's own (often extra="forbid") settings model.
_HOST_SETTING_KEYS = frozenset({
    "enabled", "secrets", "allow_writes", "write_approval_ref", "dry_run", "keyhole_base_url", "poll_limit",
    "event_level", "tick_interval_s", "keyhole_lease_env", "keyhole_lease_file", "settings"})


@dataclasses.dataclass(frozen=True)
class PluginRuntimeConfig:
    """Fallback mirroring ``cogit_plugin_protocol.PluginRuntimeConfig`` 1.0 (used only without the protocol package)."""

    settings: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    secrets: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    allow_writes: bool = False
    write_approval_ref: str | None = None
    dry_run: bool = True
    keyhole_base_url: str | None = None


def _protocol_module() -> Any:
    try:
        return importlib.import_module("cogit_plugin_protocol")
    except Exception:
        return None


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def parse_secret_ref(raw: Any) -> Any:
    """A configured reference (``"akv://vault/name"`` or ``{"scheme": ..., "ref": ...}``) as a ``SecretRef``."""
    if isinstance(raw, str):
        m = _SCHEME_RE.match(raw.strip())
        if not m:
            raise CredentialError("secret reference must look like <scheme>://<ref> (plaintext secrets are refused)")
        scheme, ref = m.group(1), m.group(2)
    elif isinstance(raw, Mapping) or (hasattr(raw, "scheme") and hasattr(raw, "ref")):
        scheme, ref = str(_get(raw, "scheme") or "").strip().lower(), str(_get(raw, "ref") or "").strip()
    else:
        raise CredentialError("secret reference must be a string or an object with scheme and ref")
    if scheme not in SECRET_SCHEMES or not ref or any(c in ref for c in "\r\n\0"):
        raise CredentialError(f"unsupported or empty secret reference (scheme {scheme!r})")
    proto = _protocol_module()
    cls = getattr(proto, "SecretRef", None) if proto is not None else None
    if cls is not None:
        with contextlib.suppress(Exception):
            return cls(scheme=scheme, ref=ref)
    return SecretRef(scheme=scheme, ref=ref)


def _strip_scheme(scheme: str, ref: str) -> str:
    prefix = f"{scheme}://"
    return ref[len(prefix):] if ref.startswith(prefix) else ref


def runtime_secrets_file(plugin_id: str, data_root: pathlib.Path | None = None) -> pathlib.Path:
    """``<DATA>/runtime/plugins/<plugin_id>-secrets.json``: written by the owner, never exposed to agents."""
    base = config.DATA if data_root is None else pathlib.Path(data_root)
    return base / "runtime" / "plugins" / f"{plugin_id}-secrets.json"


def _read_regular_json(path: pathlib.Path) -> dict[str, Any]:
    for candidate in (path, path.parent):
        if candidate.is_symlink():
            raise CredentialError("runtime secrets file refuses symlinks")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        raise CredentialError("runtime secrets file is missing") from None
    except OSError as exc:
        raise CredentialError(f"runtime secrets file cannot be opened ({type(exc).__name__})") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise CredentialError("runtime secrets file is not a regular file")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            raw = json.loads(fh.read())
    except ValueError:
        raise CredentialError("runtime secrets file is not valid JSON") from None
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(raw, dict):
        raise CredentialError("runtime secrets file must hold a JSON object")
    return raw


class BoardCredentialProvider:
    """Resolves a plugin's ``SecretRef`` through Board's credential mediation.

    ``akv``/``env``/``file`` go through ``board.keyhole.SecretResolver`` (Key Vault via ``board.fleet_secrets``) and
    only for references configured in this plugin's settings, so a plugin can't fish for other Board secrets.
    ``runtime_secret`` and ``keyhole`` read the plugin's own runtime secrets file. Values are returned to the
    plugin and kept nowhere else.
    """

    def __init__(
        self,
        plugin_id: str,
        *,
        configured: Iterable[Any] = (),
        settings: Mapping[str, Any] | None = None,
        data_root: pathlib.Path | None = None,
        resolver: Any = None,
    ) -> None:
        if not valid_plugin_id(plugin_id):
            raise ValueError(f"invalid plugin id: {plugin_id!r}")
        self._plugin_id = plugin_id
        self._configured = {(str(_get(r, "scheme")), _strip_scheme(str(_get(r, "scheme")), str(_get(r, "ref"))))
                            for r in configured}
        self._settings = dict(settings or {})
        self._data_root = data_root
        self._resolver = resolver

    def __repr__(self) -> str:
        return f"BoardCredentialProvider(plugin_id={self._plugin_id!r}, refs={len(self._configured)}, values=***)"

    __str__ = __repr__

    def _secret_resolver(self) -> Any:
        if self._resolver is None:
            from .keyhole import SecretResolver   # authority layer; imported lazily so discovery stays cheap
            self._resolver = SecretResolver()
        return self._resolver

    def _via_resolver(self, uri: str) -> str:
        try:
            secret = self._secret_resolver().resolve(uri)
        except Exception as exc:
            raise CredentialError(f"secret reference could not be resolved ({type(exc).__name__})") from None
        value = secret.reveal() if hasattr(secret, "reveal") else str(secret)
        if not value:
            raise CredentialError("secret reference resolved to an empty value")
        return value

    def _runtime_value(self, key: str) -> str:
        raw = _read_regular_json(runtime_secrets_file(self._plugin_id, self._data_root))
        value = raw.get(key)
        if not isinstance(value, str) or not value.strip():
            raise CredentialError(f"runtime secret {key!r} is missing or empty")
        return value.strip()

    def resolve(self, ref: Any) -> str:
        scheme = str(_get(ref, "scheme") or "").strip().lower()
        body = _strip_scheme(scheme, str(_get(ref, "ref") or "").strip())
        if scheme not in SECRET_SCHEMES or not body:
            raise CredentialError(f"unsupported secret scheme {scheme!r}")
        if scheme in ("akv", "env", "file"):
            if (scheme, body) not in self._configured:
                raise CredentialError(f"{scheme}:// reference is not configured for plugin {self._plugin_id}")
            return self._via_resolver(f"{scheme}://{body}")
        if scheme == "runtime_secret":
            return self._runtime_value(body)
        # keyhole: a lease token from the runtime secrets file, else a configured lease env var / file
        try:
            return self._runtime_value(body)
        except CredentialError:
            pass
        env_name = str(self._settings.get("keyhole_lease_env") or "").strip()
        if env_name:
            return self._via_resolver(f"env://{env_name}")
        lease_file = str(self._settings.get("keyhole_lease_file") or "").strip()
        if lease_file:
            return self._via_resolver(f"file://{lease_file}")
        raise CredentialError("no keyhole lease is configured")

    # aliases some providers use
    get_secret = resolve
    get = resolve


def _clean_id(raw: Any, fallback: str) -> str:
    text = _ID_CLEAN_RE.sub("-", str(raw or "").strip().lower()).strip("-_")[:64]
    return text if valid_plugin_id(text) else fallback


def _str_tuple(raw: Any) -> tuple[str, ...]:
    if raw is None or isinstance(raw, (str, bytes)):
        return (raw,) if isinstance(raw, str) and raw else ()
    try:
        return tuple(str(x) for x in raw if str(x))
    except TypeError:
        return ()


def build_manifest(cogit_plugin: Any, *, fallback_id: str) -> PluginManifest:
    """A Board ``PluginManifest`` from a cogit plugin's manifest (object or mapping); always disabled by default."""
    m = _get(cogit_plugin, "manifest") or {}
    pid = _clean_id(_get(m, "id") or _get(m, "plugin_id"), _clean_id(fallback_id, "cogit-plugin"))
    try:
        tick = float(_get(m, "tick_interval_s") or 60.0)
    except (TypeError, ValueError):
        tick = 60.0
    schema = _get(m, "settings_schema")
    return PluginManifest(
        id=pid,
        name=str(_get(m, "name") or pid)[:120],
        version=str(_get(m, "version") or "0.0.0")[:64],
        description=str(_get(m, "description") or "")[:500],
        default_enabled=False,
        tick_interval_s=max(1.0, tick),
        capabilities=_str_tuple(_get(m, "capabilities")),
        source=SOURCE,
        permissions=_str_tuple(_get(m, "permissions")),
        settings_schema=dict(schema) if isinstance(schema, Mapping) else None,
        tier=str(_get(m, "tier") or "optional"),
        webhook_auth=str(_get(m, "webhook_auth") or "none"),
        ui_slots=_str_tuple(_get(m, "ui_slots")),
    )


def _plain(value: Any) -> Any:
    """A Pydantic model, dataclass, or mapping as a plain dict."""
    if isinstance(value, Mapping):
        return dict(value)
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return dump(mode="json")
        except TypeError:
            return dump()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    return {k: v for k, v in vars(value).items() if not k.startswith("_")} if hasattr(value, "__dict__") else {}


def _short(value: Any, limit: int = MAX_FIELD_CHARS) -> str:
    return str(value)[:limit] if value is not None else ""


_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]*")


def _label(value: Any, default: str, limit: int = 40) -> str:
    """An outside value shown outside the fence (the event's kind, its id) only when it is one short token of
    [A-Za-z0-9_.:@-]; anything else (spaces, sentences) is the default there, and the whole value stays inside the
    fenced JSON."""
    out = str(value or "")
    return out if len(out) <= limit and _LABEL.fullmatch(out) else default


def fenced_detail(what: str, summary: Mapping[str, Any], marker: str, limit: int) -> str:
    """The fenced block of one event, whole within limit characters: the inner text is cut (and says so) before it is
    fenced, so the board's own cut of a long detail can never drop the closing fence line."""
    inner = json.dumps(dict(summary), ensure_ascii=False, indent=1)
    text = fence.block(what, inner, marker)
    while len(text) > limit and inner:
        inner = inner[:max(0, len(inner) - (len(text) - limit) - 8)]
        text = fence.block(what, inner + " …[cut]", marker)
    return text


def normalize_event(raw: Any, *, plugin_id: str, source_kind: str) -> dict[str, Any]:
    """A bounded, JSON-safe record of one ingress event (tainted, untrusted, no binary blobs or secret fields)."""
    d = _plain(raw)
    out: dict[str, Any] = {}
    for name in _STR_FIELDS:
        if d.get(name) not in (None, ""):
            out[name] = _short(d[name])
    if plugin_id == "github":
        metadata = d.get("metadata") or {}
        if _get(metadata, "is_pull_request") is True:
            out["kind"] = "pull_request"
        elif d.get("event_type") == "issue.updated":
            out["kind"] = "issue"
        if d.get("thread_key"):
            out["thread_id"] = _short(d["thread_key"])
    body = d.get("body_text")
    if body is None:
        body = d.get("text") if isinstance(d.get("text"), str) else ""
    body = str(body or "")
    out["body_text"] = body[:MAX_EVENT_BODY_CHARS]
    if len(body) > MAX_EVENT_BODY_CHARS:
        out["truncated"] = True
    labels = d.get("labels")
    if isinstance(labels, (list, tuple)):
        out["labels"] = [_short(x, 64) for x in labels[:20]]
    attachments = d.get("attachments")
    if isinstance(attachments, (list, tuple)):
        out["attachments"] = [{"name": _short(_get(a, "name") or _get(a, "filename") or "", 200),
                               "size": _get(a, "size") if isinstance(_get(a, "size"), int) else None}
                              for a in attachments[:20]]
    out["trust_level"] = out.get("trust_level") or "external_untrusted"
    out["tainted"] = True
    out["pluginId"] = plugin_id
    out["via"] = source_kind
    key: Any = out.get("dedupe_key") or out.get("event_id") or out.get("id")
    if not key:
        key = "sha:" + hashlib.sha256(json.dumps(out, sort_keys=True).encode()).hexdigest()[:32]
    out["dedupe_key"] = _short(key, 256)
    return out


def _events_and_cursor(result: Any) -> tuple[list[Any], Any, bool]:
    """(events, next_cursor, has_cursor) from a poll/webhook result: list, tuple, mapping or object."""
    if result is None:
        return [], None, False
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], (list, tuple)):
        return list(result[0]), result[1], True
    if isinstance(result, (list, tuple)):
        return list(result), None, False
    events = _get(result, "events")
    if events is None and not isinstance(result, Mapping):
        events = _get(result, "items")
    has_cursor = (isinstance(result, Mapping) and "next_cursor" in result) or (
        not isinstance(result, Mapping) and hasattr(result, "next_cursor"))
    return list(events or []), _get(result, "next_cursor"), has_cursor


class CogitBoardPluginAdapter(BasePlugin):
    """One discovered ``cogit.plugins`` plugin as a first-class, read-only-by-default Board plugin."""

    def __init__(self, cogit_plugin: Any, *, fallback_id: str = "cogit-plugin") -> None:
        self.cogit_plugin = cogit_plugin
        self.manifest = build_manifest(cogit_plugin, fallback_id=fallback_id)
        self._lock = threading.RLock()
        self._configured = False
        self._read_only = True

    # ---- lifecycle ---------------------------------------------------------------------------------------------
    def start(self, ctx: PluginContext) -> None:
        cfg = ctx.settings()
        allow_writes = bool(cfg.get("allow_writes") is True and str(cfg.get("write_approval_ref") or "").strip())
        raw_secrets = cfg.get("secrets") or {}
        if not isinstance(raw_secrets, Mapping):
            raise ValueError("plugin setting 'secrets' must be an object of name -> secret reference")
        refs = {str(name): parse_secret_ref(ref) for name, ref in raw_secrets.items()}
        approval = str(cfg.get("write_approval_ref") or "").strip() if allow_writes else ""
        dry_run = bool(cfg.get("dry_run", not allow_writes))
        keyhole_base_url = str(cfg.get("keyhole_base_url") or "").strip() or None
        nested = cfg.get("settings")
        if isinstance(nested, Mapping):
            safe_settings = dict(nested)
        else:
            safe_settings = {k: v for k, v in cfg.items() if k not in _HOST_SETTING_KEYS}
        runtime_cfg = self._runtime_config(allow_writes, approval, refs, safe_settings,
                                           dry_run=dry_run, keyhole_base_url=keyhole_base_url)
        provider = BoardCredentialProvider(self.manifest.id, configured=refs.values(), settings=cfg,
                                           data_root=ctx.data_dir.parent.parent)
        configure = getattr(self.cogit_plugin, "configure", None)
        if callable(configure):
            configure(runtime_cfg, provider)
        with self._lock:
            self._configured = True
            self._read_only = not allow_writes

    def _runtime_config(self, allow_writes: bool, approval: str, refs: Mapping[str, Any],
                        settings: Mapping[str, Any], *, dry_run: bool = True,
                        keyhole_base_url: str | None = None) -> Any:
        proto = _protocol_module()
        cls = getattr(proto, "PluginRuntimeConfig", None) if proto is not None else None
        if cls is not None:
            return cls(settings=dict(settings), secrets=dict(refs), allow_writes=allow_writes,
                       write_approval_ref=(approval or None), dry_run=dry_run, keyhole_base_url=keyhole_base_url)
        return PluginRuntimeConfig(settings=dict(settings), secrets=dict(refs), allow_writes=allow_writes,
                                   write_approval_ref=(approval or None), dry_run=dry_run,
                                   keyhole_base_url=keyhole_base_url)

    def stop(self, ctx: PluginContext) -> None:
        with self._lock:
            was = self._configured
            self._configured = False
        close = getattr(self.cogit_plugin, "close", None)
        if was and callable(close):
            close()

    # ---- ingestion ---------------------------------------------------------------------------------------------
    def _source(self) -> Any:
        getter = getattr(self.cogit_plugin, "ingestion_source", None)
        return getter() if callable(getter) else None

    def _event_level(self, ctx: PluginContext) -> str:
        level = str(ctx.settings().get("event_level") or "soon")
        return level if level in EVENT_LEVELS else "soon"

    def _ingest_events(self, ctx: PluginContext, raw_events: Iterable[Any], *,
                       source_kind: str) -> dict[str, Any]:
        pid = self.manifest.id
        fresh: list[dict[str, Any]] = []
        deduped = 0
        with self._lock:
            data = ctx.load_data()
            seen = [str(k) for k in (data.get("seenDedupeKeys") or []) if isinstance(k, str)]
            seen_set = set(seen)
            for raw in raw_events or []:
                ev = normalize_event(raw, plugin_id=pid, source_kind=source_kind)
                if ev["dedupe_key"] in seen_set:
                    deduped += 1
                    continue
                seen.append(ev["dedupe_key"])
                seen_set.add(ev["dedupe_key"])
                ev["ingestedAt"] = time.time()
                fresh.append(ev)
            data["seenDedupeKeys"] = seen[-MAX_DEDUPE_KEYS:]
            data["recentEvents"] = ([e for e in (data.get("recentEvents") or []) if isinstance(e, dict)]
                                    + fresh)[-MAX_RECENT_EVENTS:]
            data["ingestedCount"] = int(data.get("ingestedCount") or 0) + len(fresh)
            data["dedupedCount"] = int(data.get("dedupedCount") or 0) + deduped
            if fresh:
                data["lastIngestAt"] = time.time()
            ctx.save_data(data)
        level = self._event_level(ctx)
        for ev in fresh:
            marker = fence.new_marker()
            kind = _label(ev.get("kind") or ev.get("type"), "event")
            what = f"{self.manifest.name} {kind} via {source_kind}"
            summary: dict[str, Any] = {k: ev[k] for k in ("source", "kind", "channel", "author", "sender", "subject", "title", "url",
                                          "received_at", "trust_level", "event_id") if k in ev}
            summary["body_text"] = ev.get("body_text", "")
            text = fenced_detail(what, summary, marker, events.DETAIL_MAX)
            ident = _label(ev.get("event_id") or ev.get("id") or ev["dedupe_key"], "event", 80)
            headline = f"{pid}: new external {kind} {ident} (tainted, see fenced detail)"
            try:
                ctx.emit_event("ingress", headline, level=level, detail=text)
            except Exception as exc:
                ctx.log_decision("plugin-ingress-event-failed", f"{pid}: {type(exc).__name__}")
        return {"ingested": len(fresh), "deduped": deduped, "events": fresh}

    def tick(self, ctx: PluginContext, now: float) -> dict[str, Any]:
        return self._poll(ctx, now)

    def _poll(self, ctx: PluginContext, now: float | None = None) -> dict[str, Any]:
        source = self._source()
        if source is None or not callable(getattr(source, "poll", None)):
            return {"ok": True, "polled": False, "reason": "plugin has no ingestion source"}
        cfg = ctx.settings()
        limit = cfg.get("poll_limit", DEFAULT_POLL_LIMIT)
        limit = max(1, min(MAX_POLL_LIMIT, limit if isinstance(limit, int) and not isinstance(limit, bool)
                           else DEFAULT_POLL_LIMIT))
        cursor = ctx.load_data().get("cursor")
        events, next_cursor, has_cursor = _events_and_cursor(source.poll(cursor=cursor, limit=limit))
        res = self._ingest_events(ctx, events, source_kind="poll")
        with self._lock:
            data = ctx.load_data()
            if has_cursor and next_cursor is not None:
                data["cursor"] = _short(next_cursor, 2048)
            data["lastPollAt"] = time.time() if now is None else now
            ctx.save_data(data)
        return {"ok": True, "polled": True, "ingested": res["ingested"], "deduped": res["deduped"],
                "cursorPresent": "cursor" in data}

    def handle_webhook(self, ctx: PluginContext, headers: Mapping[str, str], raw_body: bytes) -> dict[str, Any]:
        if len(raw_body) > MAX_WEBHOOK_BODY_BYTES:
            raise ValueError("webhook body too large")
        source = self._source()
        handler = getattr(source, "handle_webhook", None) if source is not None else None
        if not callable(handler):
            raise NotImplementedError(f"plugin {self.manifest.id} does not accept webhooks")
        events, _, _ = _events_and_cursor(handler(dict(headers), bytes(raw_body)))
        res = self._ingest_events(ctx, events, source_kind="webhook")
        return {"ok": True, "pluginId": self.manifest.id, **res}

    # ---- actions, status, card ---------------------------------------------------------------------------------
    def _tools(self) -> list[dict[str, Any]]:
        provider = getattr(self.cogit_plugin, "tool_provider", None)
        provider = provider() if callable(provider) else provider
        lister = getattr(provider, "list_tools", None) or getattr(self.cogit_plugin, "list_tools", None)
        if not callable(lister):
            return []
        return [{"name": _short(_get(t, "name"), 120), "description": _short(_get(t, "description")),
                 "read_only": bool(_get(t, "read_only", True)),
                 "required_capabilities": list(_str_tuple(_get(t, "required_capabilities")))}
                for t in (lister() or [])]

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action == "poll":
            return self._poll(ctx)
        if action == "health":
            check = getattr(self.cogit_plugin, "health_check", None)
            if not callable(check):
                return {"ok": True, "health": "unknown"}
            raw = check()
            health = _plain(raw) if not isinstance(raw, (str, bool, int, float)) and raw is not None else raw
            return {"ok": True, "health": json.loads(json.dumps(health, default=str))}
        if action == "events":
            limit = params.get("limit", 20)
            limit = max(1, min(MAX_RECENT_EVENTS, limit if isinstance(limit, int) and not isinstance(limit, bool)
                               else 20))
            return {"ok": True, "events": (ctx.load_data().get("recentEvents") or [])[-limit:]}
        if action == "tools":
            return {"ok": True, "tools": self._tools()}
        return super().handle_action(ctx, action, params)

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        data = ctx.load_data()
        with self._lock:
            read_only = self._read_only
        return {
            "ok": True,
            "ingestedCount": int(data.get("ingestedCount") or 0),
            "dedupedCount": int(data.get("dedupedCount") or 0),
            "cursorPresent": bool(data.get("cursor")),
            "readOnly": read_only,
            "capabilities": list(self.manifest.capabilities),
            "webhookAuth": self.manifest.webhook_auth,
            "lastPollAt": data.get("lastPollAt"),
        }

    def card(self, ctx: PluginContext) -> dict[str, Any] | None:
        st = self.status(ctx)
        return {
            "pluginId": self.manifest.id,
            "title": self.manifest.name,
            "status": "ok",
            "headline": f"{st['ingestedCount']} ingested, {st['dedupedCount']} duplicates skipped",
            "details": [f"read-only: {'yes' if st['readOnly'] else 'no'}", f"webhook auth: {st['webhookAuth']}"],
            "metrics": {k: st[k] for k in ("ingestedCount", "dedupedCount", "cursorPresent", "readOnly",
                                           "lastPollAt")},
            "actions": [{"id": "poll", "label": "Poll now"}, {"id": "health", "label": "Health check"}],
        }

    def recent_events(self, ctx: PluginContext, limit: int) -> list[dict[str, Any]]:
        return [e for e in (ctx.load_data().get("recentEvents") or []) if isinstance(e, dict)][-limit:]


def _instantiate(loaded: Any) -> Any:
    """An entry point may name a plugin instance, a class, or a zero-argument factory."""
    if isinstance(loaded, type) or (callable(loaded) and not hasattr(loaded, "manifest")):
        return loaded()
    return loaded


def discover_cogit_entry_points() -> tuple[list[BoardPlugin], dict[str, str]]:
    """Wrap every installed ``cogit.plugins`` entry point; a broken one is reported in ``errors`` and skipped."""
    found: list[BoardPlugin] = []
    errors: dict[str, str] = {}
    try:
        eps = list(importlib.metadata.entry_points(group=COGIT_ENTRY_POINT_GROUP))
    except Exception as exc:
        return [], {COGIT_ENTRY_POINT_GROUP: f"{type(exc).__name__}: {exc}"}
    for ep in eps:
        label = f"{SOURCE}:{ep.name}"
        try:
            obj = _instantiate(ep.load())
            if _get(obj, "manifest") is None:
                raise TypeError("cogit plugin has no manifest")
            found.append(CogitBoardPluginAdapter(obj, fallback_id=str(ep.name)))
        except BaseException as exc:            # a broken package may even SystemExit while importing
            if isinstance(exc, KeyboardInterrupt):
                raise
            errors[label] = f"{type(exc).__name__}: {exc}"
    return found, errors

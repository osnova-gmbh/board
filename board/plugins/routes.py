"""Declarative HTTP route mounting for the plugin host.

``board/web.py`` no longer carries an ``if path == "/api/plugins/..."`` branch per endpoint: it asks :data:`ROUTER`
whether a request is mounted here and hands it over. Routes are declared as data (method, path or prefix, stage, a
handler) and matched in O(1) for exact paths. Handlers receive a transport-free :class:`RouteRequest` and return
``(status, json_body)``, so they are unit-testable without a socket and the server keeps one place for auth and I/O.

Two stages keep the board's authentication order exactly as it was:

- ``public``: matched *before* the board's cookie/session checks (only ``POST /api/plugins/webhook/<id>``, which the
  plugin authenticates with its own signature). Its handler reads the raw body itself through ``RouteRequest.read_raw``,
  after its own size check; it may raise :class:`RouteRefused` to have the server refuse without reading the body.
- ``page`` (default): matched where the old branches were, after the board's auth checks, with the JSON body already
  parsed. ``authed`` tells a handler whether the caller is the authenticated board page.

Plugins mount their own routes, namespaced under ``/api/plugin/<plugin-id>/`` so they can never shadow a core
``/api/*`` path: :func:`mount_plugin_routes` at runtime, or lazily: a plugin object that defines ``routes()``
(returning :class:`RouteSpec`-shaped dicts or objects) is asked for them on the first request to its namespace, which
is also the plugin's first use (the registry imports it then). Plugin routes answer only while the plugin is enabled.
"""
from __future__ import annotations

import importlib
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH"})
STAGES = frozenset({"public", "page"})
PLUGIN_PREFIX = "/api/plugin/"
PAGE_ONLY = "only the board page may do this"

RouteResult = tuple[int, Any]


class RouteRefused(Exception):
    """Refuse the request without reading its body (the server drains and closes, as ``_refuse`` does)."""

    def __init__(self, code: int, why: str) -> None:
        super().__init__(why)
        self.code = code
        self.why = why


@dataclass(frozen=True)
class RouteRequest:
    method: str
    path: str                                           # without the query string
    query: Mapping[str, list[str]] = field(default_factory=dict)
    body: Mapping[str, Any] = field(default_factory=dict)
    headers: Any = field(default_factory=dict)                # a Mapping or the server's email.message.Message
    authed: bool = False
    raw_query: str = ""
    read_raw: Callable[[int], bytes] | None = None
    params: Mapping[str, str] = field(default_factory=dict)   # {"tail": ...} for prefix routes

    def q(self, name: str, default: str = "") -> str:
        """The first value of a query parameter, stripped."""
        return ((self.query.get(name) or [default])[0] or "").strip()


Handler = Callable[[RouteRequest], RouteResult]


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    handler: Handler
    prefix: bool = False
    stage: str = "page"
    page_only: bool = False                             # refuse unless the caller is the authenticated board page
    owner: str = "host"
    summary: str = ""

    def describe(self) -> dict[str, Any]:
        return {"method": self.method, "path": self.path + ("*" if self.prefix else ""), "stage": self.stage,
                "pageOnly": self.page_only, "owner": self.owner, "summary": self.summary}


class Router:
    """A thread-safe table of mounted routes: exact paths in a dict, prefixes checked longest first."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._exact: dict[tuple[str, str], Route] = {}
        self._prefixes: tuple[Route, ...] = ()

    def add(self, method: str, path: str, handler: Handler, *, prefix: bool = False, stage: str = "page",
            page_only: bool = False, owner: str = "host", summary: str = "", replace: bool = False) -> Route:
        m = method.upper()
        if m not in METHODS:
            raise ValueError(f"unsupported method: {method!r}")
        if stage not in STAGES:
            raise ValueError(f"unsupported stage: {stage!r}")
        if not path.startswith("/") or "?" in path or "#" in path:
            raise ValueError(f"route path must be absolute and carry no query: {path!r}")
        route = Route(m, path, handler, prefix, stage, page_only, owner, summary)
        with self._lock:
            if prefix:
                if not replace and any(r.method == m and r.path == path for r in self._prefixes):
                    raise ValueError(f"route already mounted: {m} {path}*")
                kept = [r for r in self._prefixes if not (r.method == m and r.path == path)]
                self._prefixes = tuple(sorted([*kept, route], key=lambda r: -len(r.path)))
            else:
                if not replace and (m, path) in self._exact:
                    raise ValueError(f"route already mounted: {m} {path}")
                self._exact = {**self._exact, (m, path): route}
        return route

    def route(self, method: str, path: str, **kw: Any) -> Callable[[Handler], Handler]:
        """Decorator form of :meth:`add`."""
        def deco(fn: Handler) -> Handler:
            self.add(method, path, fn, **kw)
            return fn
        return deco

    def remove_owner(self, owner: str) -> int:
        with self._lock:
            before = len(self._exact) + len(self._prefixes)
            self._exact = {k: r for k, r in self._exact.items() if r.owner != owner}
            self._prefixes = tuple(r for r in self._prefixes if r.owner != owner)
            return before - len(self._exact) - len(self._prefixes)

    def match(self, method: str, path: str, *, stage: str = "page") -> Route | None:
        m = method.upper()
        r = self._exact.get((m, path))
        if r is not None:
            return r if r.stage == stage else None
        for r in self._prefixes:
            if r.method == m and r.stage == stage and path.startswith(r.path):
                return r
        return None

    def dispatch(self, route: Route, req: RouteRequest) -> RouteResult:
        if route.page_only and not req.authed:
            return 403, {"error": PAGE_ONLY}
        if route.prefix:
            req = RouteRequest(req.method, req.path, req.query, req.body, req.headers, req.authed, req.raw_query,
                               req.read_raw, {**req.params, "tail": req.path[len(route.path):]})
        return route.handler(req)

    def routes(self) -> list[Route]:
        return sorted([*self._exact.values(), *self._prefixes], key=lambda r: (r.path, r.method))


ROUTER = Router()


# ---- the plugin host's own endpoints (paths, bodies, status codes and messages exactly as before) ----------------------

def _plugins() -> Any:
    # Through sys.modules (not the package attribute, which can be stale after sys.modules was swapped), so the host
    # and the modules it imports lazily are always one generation.
    host = importlib.import_module(f"{__package__}.host")
    host.ensure_builtins_registered()
    return host


def _get_plugins(req: RouteRequest) -> RouteResult:
    pid = req.q("id") or None
    try:
        return 200, _plugins().view(plugin_id=pid)
    except KeyError:
        return 404, {"error": f"unknown plugin: {pid}"}
    except Exception as e:
        return 500, {"error": f"couldn't inspect plugins: {type(e).__name__}"}


def _get_events(req: RouteRequest) -> RouteResult:
    pid = req.q("id") or None
    try:
        limit = int((req.query.get("limit") or ["50"])[0])
    except ValueError:
        return 400, {"error": "limit must be an integer"}
    try:
        return 200, {"events": _plugins().recent_ingress_events(plugin_id=pid, limit=limit)}
    except KeyError:
        return 404, {"error": f"unknown plugin: {pid}"}
    except Exception as e:
        return 500, {"error": f"couldn't read plugin events: {type(e).__name__}"}


def _post_toggle(req: RouteRequest) -> RouteResult:
    pid, enabled = req.body.get("id"), req.body.get("enabled")
    if not isinstance(pid, str) or not pid.strip():
        return 400, {"error": "id must be a non-empty plugin id"}
    if not isinstance(enabled, bool):
        return 400, {"error": "enabled must be a boolean"}
    try:
        info = _plugins().set_enabled(pid.strip(), enabled)
    except KeyError:
        return 404, {"error": f"unknown plugin: {pid.strip()}"}
    except ValueError as e:
        return 400, {"error": str(e)}
    except RuntimeError as e:
        return 409, {"error": str(e)}
    except Exception as e:
        return 500, {"error": f"plugin toggle failed: {type(e).__name__}"}
    return 200, {"ok": True, "plugin": info}


def _post_reload(req: RouteRequest) -> RouteResult:
    try:
        return 200, {"ok": True, **_plugins().reload()}
    except Exception as e:
        return 500, {"error": f"plugin reload failed: {type(e).__name__}"}


def _post_install(req: RouteRequest) -> RouteResult:
    body = req.body
    source = body.get("source") if body.get("source") is not None else body.get("path")
    force = body.get("force", False)
    if not isinstance(source, str) or not source.strip() or "\0" in source:
        return 400, {"error": "source must be a non-empty local directory or .zip path"}
    if not isinstance(force, bool):
        return 400, {"error": "force must be a boolean"}
    try:
        res = _plugins().install_plugin(source.strip(), force=force)
    except FileExistsError as e:
        return 409, {"error": str(e)}
    except (FileNotFoundError, ValueError) as e:
        return 400, {"error": str(e)}
    except RuntimeError as e:
        return 409, {"error": str(e)}
    except Exception as e:
        return 500, {"error": f"plugin install failed: {type(e).__name__}"}
    return 200, {"ok": True, "id": res["id"], "manifest": res["manifest"], "plugin": res["plugin"],
                 "card": res["plugin"].get("card")}


def _post_uninstall(req: RouteRequest) -> RouteResult:
    pid = req.body.get("id")
    if not isinstance(pid, str) or not pid.strip():
        return 400, {"error": "id must be a non-empty plugin id"}
    try:
        res = _plugins().uninstall_plugin(pid.strip())
    except KeyError:
        return 404, {"error": f"unknown plugin: {pid.strip()}"}
    except ValueError as e:
        return 400, {"error": str(e)}
    except Exception as e:
        return 500, {"error": f"plugin uninstall failed: {type(e).__name__}"}
    if not res.get("settingsCleared", True):
        # The folder is gone but plugins.<id> is still in the settings file: say so, and uninstalling again retries it.
        return 500, {**res, "error": f"{res['id']} was removed, but its settings could not be cleared "
                                     f"({res.get('settingsError')}); uninstall it again to retry"}
    return 200, {"ok": True, **res}


def _post_config(req: RouteRequest) -> RouteResult:
    pid = req.body.get("id")
    if not isinstance(pid, str) or not pid.strip():
        return 400, {"error": "id must be a non-empty plugin id"}
    try:
        return 200, {"ok": True, "plugin": _plugins().configure_plugin(pid.strip(), req.body.get("settings"))}
    except KeyError:
        return 404, {"error": f"unknown plugin: {pid.strip()}"}
    except ValueError as e:
        return 400, {"error": str(e)}
    except RuntimeError as e:
        return 409, {"error": str(e)}
    except Exception as e:
        return 500, {"error": f"plugin config failed: {type(e).__name__}"}


def _post_action(req: RouteRequest) -> RouteResult:
    pid, action, params = req.body.get("id"), req.body.get("action"), req.body.get("params")
    if not isinstance(pid, str) or not pid.strip():
        return 400, {"error": "id must be a non-empty plugin id"}
    if not isinstance(action, str) or not action.strip():
        return 400, {"error": "action must be a non-empty string"}
    if params is not None and not isinstance(params, dict):
        return 400, {"error": "params must be a JSON object"}
    try:
        result = _plugins().run_action(pid.strip(), action.strip(), params or {})
    except KeyError:
        return 404, {"error": f"unknown plugin: {pid.strip()}"}
    except ValueError as e:
        return 400, {"error": str(e)}
    except RuntimeError as e:
        return 409, {"error": str(e)}
    except Exception as e:
        return 500, {"error": f"plugin action failed: {type(e).__name__}"}
    return 200, {"ok": True, "pluginId": pid.strip(), "action": action.strip(), "result": result}


def _post_webhook(req: RouteRequest) -> RouteResult:
    """An outside delivery, authenticated by the plugin's own signature check (Plugin Host v2 ``webhook_auth``),
    never by the board's cookie. Credentials in the query string are refused."""
    from urllib.parse import parse_qs

    from .cogit import MAX_WEBHOOK_BODY_BYTES
    if {k.lower() for k in parse_qs(req.raw_query, keep_blank_values=True)} & {"token", "secret", "api_key", "apikey"}:
        raise RouteRefused(400, "credentials in the query string are refused: sign the body instead")
    try:
        size = max(0, int(req.headers.get("Content-Length", 0) or 0))
    except ValueError:
        raise RouteRefused(400, "bad request") from None
    if size > MAX_WEBHOOK_BODY_BYTES:
        raise RouteRefused(413, "too large")
    raw = req.read_raw(size) if (size and req.read_raw is not None) else b""
    pid = req.params.get("tail", "")
    # The caller is unauthenticated: unknown, disabled and webhook-less plugins all answer the same 404 (no way to list
    # what is installed), and no message from plugin code is sent back to it.
    headers = {k: v for k, v in req.headers.items() if k.lower() not in _WEBHOOK_DROPPED_HEADERS}
    try:
        res = _plugins().dispatch_webhook(pid, headers, raw)
    except (KeyError, RuntimeError):          # unknown, disabled or not running, NotImplementedError (no handler)
        return 404, {"error": "unknown plugin"}
    except PermissionError:
        return 401, {"error": "webhook signature refused"}
    except ValueError:
        return 400, {"error": "webhook refused"}
    except Exception as e:
        return 500, {"error": f"plugin webhook failed: {type(e).__name__}"}
    return 200, res


# The board's own credentials never reach a plugin's webhook handler.
_WEBHOOK_DROPPED_HEADERS = frozenset({"cookie", "authorization", "proxy-authorization"})


def _get_routes(req: RouteRequest) -> RouteResult:
    return 200, {"routes": [r.describe() for r in ROUTER.routes()]}


def _get_bus(req: RouteRequest) -> RouteResult:
    bus = importlib.import_module(f"{__package__}.event_bus")._BUS
    return 200, {"bus": bus.stats() if bus is not None else None}


# ---- plugin-declared routes ------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class RouteSpec:
    """What a plugin's ``routes()`` returns (or an equivalent mapping): ``path`` is relative to its namespace."""

    method: str
    path: str
    handler: Handler
    page_only: bool = True
    summary: str = ""


_mounted_plugins: set[str] = set()
_mount_lock = threading.RLock()


def _spec_field(spec: Any, name: str, default: Any = None) -> Any:
    return spec.get(name, default) if isinstance(spec, Mapping) else getattr(spec, name, default)


def mount_plugin_routes(plugin_id: str, specs: Iterable[Any], router: Router | None = None) -> list[Route]:
    """Mount a plugin's routes under ``/api/plugin/<plugin_id>/`` (replacing what it mounted before)."""
    from .host import valid_plugin_id
    if not valid_plugin_id(plugin_id):
        raise ValueError(f"invalid plugin id: {plugin_id!r}")
    target = ROUTER if router is None else router
    owner = f"plugin:{plugin_id}"
    target.remove_owner(owner)
    mounted: list[Route] = []
    for spec in specs:
        rel = str(_spec_field(spec, "path", "") or "").strip("/")
        handler = _spec_field(spec, "handler")
        if not callable(handler) or (rel and any(p in ("", ".", "..") for p in rel.split("/"))):
            raise ValueError(f"plugin {plugin_id}: bad route spec {rel!r}")
        mounted.append(target.add(str(_spec_field(spec, "method", "GET")), f"{PLUGIN_PREFIX}{plugin_id}/{rel}",
                                  _guard_enabled(plugin_id, handler), stage="page", owner=owner,
                                  page_only=bool(_spec_field(spec, "page_only", True)),
                                  summary=str(_spec_field(spec, "summary", "") or ""), replace=True))
    return mounted


def _guard_enabled(plugin_id: str, handler: Handler) -> Handler:
    def guarded(req: RouteRequest) -> RouteResult:
        host = _plugins()
        try:
            if not host.REGISTRY.is_enabled(plugin_id):
                return 409, {"error": f"plugin {plugin_id} is disabled"}
        except KeyError:
            return 404, {"error": f"unknown plugin: {plugin_id}"}
        try:
            return handler(req)
        except (KeyError, ValueError) as e:
            return 400, {"error": str(e)}
        except Exception as e:
            return 500, {"error": f"plugin route failed: {type(e).__name__}"}
    return guarded


def match_lazy(method: str, path: str, router: Router | None = None) -> Route | None:
    """Match a page route, mounting a plugin's declared routes on the first request to its namespace."""
    target = ROUTER if router is None else router
    found = target.match(method, path)
    if found is not None or not path.startswith(PLUGIN_PREFIX):
        return found
    plugin_id = path[len(PLUGIN_PREFIX):].split("/", 1)[0]
    from .host import valid_plugin_id
    if not valid_plugin_id(plugin_id):
        return None
    with _mount_lock:                                # one mounting at a time: a concurrent first request waits
        if plugin_id not in _mounted_plugins:        # for the routes instead of missing them
            host = _plugins()
            plugin = host.REGISTRY.get(plugin_id)
            declare = getattr(plugin, "routes", None) if plugin is not None else None
            if callable(declare):
                try:
                    mount_plugin_routes(plugin_id, declare() or (), target)
                except Exception as exc:
                    print(f"plugins: {plugin_id} routes() failed: {type(exc).__name__}: {exc}", flush=True)
            _mounted_plugins.add(plugin_id)
    return target.match(method, path)


def forget_plugin_routes(plugin_id: str) -> None:
    """Unmount a plugin's routes so the next request asks its ``routes()`` again. The registry calls this whenever
    the plugin is replaced, unregistered, reloaded or removed, so no handler of an old plugin object keeps answering."""
    with _mount_lock:
        _mounted_plugins.discard(plugin_id)
        ROUTER.remove_owner(f"plugin:{plugin_id}")


def _register_host_routes(router: Router) -> None:
    router.add("GET", "/api/plugins", _get_plugins, summary="plugins overview and cards (?id= for one)")
    router.add("GET", "/api/plugins/events", _get_events, summary="recent ingress events (?id=, ?limit=)")
    router.add("GET", "/api/plugins/routes", _get_routes, summary="the mounted plugin routes")
    router.add("GET", "/api/plugins/bus", _get_bus, summary="event bus counters and dispatch latency")
    router.add("POST", "/api/plugins/toggle", _post_toggle, summary="enable or disable a plugin {id, enabled}")
    router.add("POST", "/api/plugins/reload", _post_reload, page_only=True, summary="rediscover external plugins")
    router.add("POST", "/api/plugins/install", _post_install, page_only=True,
               summary="install a local plugin directory or .zip {source, force}")
    router.add("POST", "/api/plugins/uninstall", _post_uninstall, page_only=True,
               summary="uninstall a drop-in plugin {id}")
    router.add("POST", "/api/plugins/config", _post_config, page_only=True,
               summary="save a plugin's settings {id, settings}")
    router.add("POST", "/api/plugins/action", _post_action, summary="run a plugin action {id, action, params}")
    router.add("POST", "/api/plugins/webhook/", _post_webhook, prefix=True, stage="public",
               summary="signed inbound webhook for a plugin")


_register_host_routes(ROUTER)

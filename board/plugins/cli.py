"""Dynamic, lazy Board CLI generated from self-describing specs.

Modeled on an OpenAPI-driven CLI: nothing here hardcodes a plugin's commands. Every *provider* (the board itself, the
mounted HTTP routes, and each registered plugin) answers ``describe()`` with a spec::

    {"name": "storage-manager", "summary": "...",
     "operations": [{"name": "inventory", "summary": "...", "readOnly": true,
                     "params": [{"name": "categories", "type": "list", "help": "..."},
                                {"name": "pressure", "type": "str", "choices": ["ok", "warn", "critical"]}]}]}

and the CLI turns it into ``board-cli <provider> <operation> --param value`` subcommands, with types
(``str``/``int``/``float``/``bool``/``list``/``json``), choices, defaults and required flags checked by ``argparse``.

Lazy at every step:

- ``board-cli --help`` lists providers from their manifests only: no plugin module is imported.
- ``board-cli <provider> --help`` reads only that provider's spec. Built-in plugins ship a static spec, so even this
  imports nothing of theirs; a plugin without one is loaded to ask its ``describe()``.
- ``board-cli <provider> <op>`` loads that one plugin (a first use in the lazy registry) and runs the operation.

Humans get readable output; the Supervisor and scripts pass ``--json`` (one JSON document on stdout, errors as
``{"ok": false, "error": ...}`` with exit code 1) and ``board-cli describe`` for the full machine-readable catalogue.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

PARAM_TYPES = frozenset({"str", "int", "float", "bool", "list", "json"})
CORE = "board"
ROUTES = "api"
PROG = "board-cli"


class SpecError(ValueError):
    """A provider's ``describe()`` spec is malformed."""


@dataclass(frozen=True)
class ParamSpec:
    name: str
    type: str = "str"
    required: bool = False
    default: Any = None
    help: str = ""
    choices: tuple[Any, ...] = ()

    @property
    def flag(self) -> str:
        return "--" + self.name.replace("_", "-")


@dataclass(frozen=True)
class OperationSpec:
    name: str
    summary: str = ""
    params: tuple[ParamSpec, ...] = ()
    read_only: bool = False
    action: str = ""                      # the plugin action it runs (default: its name)

    @property
    def command(self) -> str:
        return self.name.replace("_", "-")


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    summary: str = ""
    operations: tuple[OperationSpec, ...] = ()

    def op(self, command: str) -> OperationSpec | None:
        return next((o for o in self.operations if o.command == command or o.name == command), None)


def parse_spec(raw: Mapping[str, Any]) -> ProviderSpec:
    """Validate a ``describe()`` result into a :class:`ProviderSpec` (refusing anything malformed)."""
    if not isinstance(raw, Mapping):
        raise SpecError("describe() must return a mapping")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise SpecError("spec needs a name")
    ops: list[OperationSpec] = []
    seen: set[str] = set()
    for o in raw.get("operations") or ():
        if not isinstance(o, Mapping) or not str(o.get("name") or "").strip():
            raise SpecError(f"{name}: every operation needs a name")
        oname = str(o["name"]).strip()
        cmd = oname.replace("_", "-")
        if cmd in seen:
            raise SpecError(f"{name}: duplicate operation {oname!r}")
        seen.add(cmd)
        params: list[ParamSpec] = []
        pnames: set[str] = set()
        for p in o.get("params") or ():
            if not isinstance(p, Mapping) or not str(p.get("name") or "").strip():
                raise SpecError(f"{name}.{oname}: every param needs a name")
            ptype = str(p.get("type") or "str")
            if ptype not in PARAM_TYPES:
                raise SpecError(f"{name}.{oname}: param {p['name']!r} has unknown type {ptype!r}")
            pname = str(p["name"]).strip()
            if pname in pnames or pname in ("json", "help", "data"):
                raise SpecError(f"{name}.{oname}: param name {pname!r} is taken")
            pnames.add(pname)
            params.append(ParamSpec(pname, ptype, bool(p.get("required", False)), p.get("default"),
                                    str(p.get("help") or ""), tuple(p.get("choices") or ())))
        ops.append(OperationSpec(oname, str(o.get("summary") or ""), tuple(params), bool(o.get("readOnly", False)),
                                 str(o.get("action") or oname)))
    return ProviderSpec(name, str(raw.get("summary") or ""), tuple(ops))


def spec_to_dict(spec: ProviderSpec) -> dict[str, Any]:
    return {"name": spec.name, "summary": spec.summary, "operations": [
        {"name": o.name, "command": o.command, "summary": o.summary, "readOnly": o.read_only, "action": o.action,
         "params": [{"name": p.name, "flag": p.flag, "type": p.type, "required": p.required, "default": p.default,
                     "help": p.help, **({"choices": list(p.choices)} if p.choices else {})} for p in o.params]}
        for o in spec.operations]}


# ---- providers ------------------------------------------------------------------------------------------------------

@dataclass
class Provider:
    """A CLI provider: its name and summary are static (listing costs nothing); spec and runner load on demand."""

    name: str
    summary: str
    load_spec: Callable[[], Mapping[str, Any]]
    run: Callable[[OperationSpec, dict[str, Any]], Any]
    kind: str = "plugin"
    _spec: ProviderSpec | None = field(default=None, repr=False)

    def spec(self) -> ProviderSpec:
        if self._spec is None:
            self._spec = parse_spec(self.load_spec())
        return self._spec


def _host() -> Any:
    # sys.modules, not the package attribute: ``from . import host`` can hand back a stale host module after something
    # swapped sys.modules (a test harness, a reload), while the host's own lazy imports resolve through sys.modules.
    return importlib.import_module(f"{__package__}.host")


def _registry() -> Any:
    h = _host()
    h.ensure_builtins_registered()
    return h.REGISTRY


CORE_SPEC: dict[str, Any] = {
    "name": CORE,
    "summary": "Board plugin host operations",
    "operations": [
        {"name": "plugins", "summary": "list plugins with state (no plugin is loaded)", "readOnly": True,
         "params": []},
        {"name": "show", "summary": "one plugin's full status and card (loads it)", "readOnly": True,
         "params": [{"name": "id", "type": "str", "required": True, "help": "plugin id"}]},
        {"name": "enable", "summary": "enable a plugin (persisted in board-settings.json)",
         "params": [{"name": "id", "type": "str", "required": True, "help": "plugin id"}]},
        {"name": "disable", "summary": "disable a plugin (persisted in board-settings.json)",
         "params": [{"name": "id", "type": "str", "required": True, "help": "plugin id"}]},
        {"name": "reload", "summary": "rediscover external plugins", "params": []},
        {"name": "install", "summary": "install a local plugin directory or .zip (disabled by default)",
         "params": [{"name": "source", "type": "str", "required": True, "help": "directory or .zip path"},
                    {"name": "force", "type": "bool", "default": False, "help": "replace an installed copy"}]},
        {"name": "remove", "summary": "remove an installed drop-in plugin",
         "params": [{"name": "id", "type": "str", "required": True, "help": "plugin id"}]},
        {"name": "action", "summary": "run any plugin action by name",
         "params": [{"name": "id", "type": "str", "required": True, "help": "plugin id"},
                    {"name": "action", "type": "str", "required": True, "help": "action name"},
                    {"name": "params", "type": "json", "default": {}, "help": "action params as a JSON object"}]},
        {"name": "events", "summary": "recent ingress events", "readOnly": True,
         "params": [{"name": "id", "type": "str", "help": "only this plugin"},
                    {"name": "limit", "type": "int", "default": 50, "help": "at most this many"}]},
        {"name": "load-stats", "summary": "which plugins were loaded lazily, and how long each import took",
         "readOnly": True, "params": []},
        {"name": "storage-inventory", "summary": "what takes disk space, by category (GET /api/storage)",
         "readOnly": True,
         "params": [{"name": "categories", "type": "list", "help": "only these storage categories"},
                    {"name": "pressure", "type": "str", "choices": ["ok", "warn", "critical"],
                     "help": "pretend this disk pressure"}]},
        {"name": "storage-prune", "summary": "prune safe-to-delete storage (POST /api/storage/prune; dry run unless "
                                             "--no-dry-run)",
         "params": [{"name": "dry_run", "type": "bool", "default": True, "help": "only list what would go"},
                    {"name": "categories", "type": "list", "help": "only these storage categories"},
                    {"name": "pressure", "type": "str", "choices": ["ok", "warn", "critical"],
                     "help": "pretend this disk pressure"}]},
        {"name": "resources", "summary": "the board's resources, or one by --id (GET /api/resources)",
         "readOnly": True,
         "params": [{"name": "id", "type": "str", "help": "one resource"},
                    {"name": "kind", "type": "str", "help": "only this kind"},
                    {"name": "environment_class", "type": "str", "help": "only this environment class"},
                    {"name": "owner_scope", "type": "str", "help": "only this owner scope"},
                    {"name": "status", "type": "str", "help": "only this status"}]},
        {"name": "super-feed", "summary": "Super's feed (GET /api/super/feed)", "readOnly": True,
         "params": [{"name": "limit", "type": "int", "default": 20, "help": "at most this many"},
                    {"name": "tier", "type": "int", "help": "only this tier"}]},
        {"name": "super-chat", "summary": "Super's chat (GET /api/super/chat)", "readOnly": True,
         "params": [{"name": "limit", "type": "int", "default": 50, "help": "at most this many"},
                    {"name": "fork", "type": "str", "default": "", "help": "a forked conversation"}]},
    ],
}


def _run_core(op: OperationSpec, args: dict[str, Any]) -> Any:
    h = _host()
    reg = _registry()
    if op.name == "plugins":
        from .registry import is_loaded
        out = []
        for pid in reg.list_ids():
            with reg._lock:
                rec = reg._records.get(pid)
            if rec is None:
                continue
            m = rec.plugin.manifest
            out.append({"id": pid, "name": m.name, "version": m.version, "source": m.source,
                        "enabled": reg.is_enabled(pid), "running": rec.running, "loaded": is_loaded(rec.plugin)})
        return {"plugins": out}
    if op.name == "show":
        return reg.describe_one(args["id"])
    if op.name in ("enable", "disable"):
        try:
            return reg.set_enabled(args["id"], op.name == "enable", persist=True)
        finally:
            reg.stop_all()                   # the CLI process does not keep background work running
    if op.name == "reload":
        return h.reload()
    if op.name == "install":
        return h.install_plugin(args["source"], force=bool(args.get("force")))
    if op.name == "remove":
        return h.remove_plugin(args["id"])
    if op.name == "action":
        params = args.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError("--params must be a JSON object")
        return reg.run_action(args["id"], args["action"], params)
    if op.name == "events":
        return {"events": reg.recent_ingress_events(plugin_id=args.get("id"), limit=int(args.get("limit") or 50))}
    if op.name == "load-stats":
        from .registry import load_stats
        return {"loaded": load_stats()}
    if op.name in ("storage-inventory", "storage-prune"):
        storage = importlib.import_module("board.storage")
        cats = list(args.get("categories") or []) or None
        bad = [c for c in cats or () if c not in storage.CATEGORIES]
        if bad:
            raise ValueError("unknown storage category: " + ", ".join(bad))
        if op.name == "storage-inventory":
            return storage.inventory(categories=cats, pressure_override=args.get("pressure"))
        return storage.prune(dry_run=bool(args.get("dry_run", True)), categories=cats,
                             pressure_override=args.get("pressure"))
    if op.name == "resources":
        db, resources, store = (importlib.import_module(f"board.{m}") for m in ("db", "resources", "store"))
        repo_store = store.board_store()
        if not isinstance(repo_store, db.SqliteBoardStore):
            raise RuntimeError("SQLite store unavailable")
        if args.get("id"):
            item = resources.get_resource(repo_store, args["id"])
            if item is None:
                raise KeyError(args["id"])
            return {"resource": item}
        return {"resources": resources.list_resources(
            repo_store, kind=args.get("kind") or "", environment_class=args.get("environment_class") or "",
            owner_scope=args.get("owner_scope") or "", status=args.get("status") or "")}
    if op.name in ("super-feed", "super-chat"):
        super_agent = importlib.import_module("board.super_agent")
        if op.name == "super-feed":
            return super_agent.get_feed(limit=int(args.get("limit") or 20), tier=args.get("tier"))
        return super_agent.get_chat(limit=int(args.get("limit") or 50), fork=str(args.get("fork") or ""))
    raise ValueError(f"unknown board operation: {op.name}")


def _route_op_name(method: str, path: str) -> str:
    tail = path.rstrip("/").removeprefix("/api/").replace("/", "-") or "root"
    return f"{method.lower()}-{tail}"


def _routes_spec() -> dict[str, Any]:
    from .routes import ROUTER
    ops = []
    for r in ROUTER.routes():
        if r.stage != "page" or r.prefix:
            continue
        params: list[dict[str, Any]] = [{"name": "query", "type": "list", "help": "query parameters as key=value"}]
        if r.method != "GET":
            params.append({"name": "body", "type": "json", "default": {}, "help": "JSON request body"})
        ops.append({"name": _route_op_name(r.method, r.path), "summary": f"{r.method} {r.path}: {r.summary}",
                    "readOnly": r.method == "GET", "action": f"{r.method} {r.path}", "params": params})
    return {"name": ROUTES, "summary": "every mounted plugin HTTP route, called in-process", "operations": ops}


def _run_route(op: OperationSpec, args: dict[str, Any]) -> Any:
    from .routes import ROUTER, RouteRequest
    method, path = op.action.split(" ", 1)
    query: dict[str, list[str]] = {}
    for item in args.get("query") or ():
        k, sep, v = str(item).partition("=")
        if not sep:
            raise ValueError(f"--query wants key=value, got {item!r}")
        query.setdefault(k, []).append(v)
    route = ROUTER.match(method, path)
    if route is None:
        raise ValueError(f"route is no longer mounted: {method} {path}")
    body = args.get("body") or {}
    if not isinstance(body, dict):
        raise ValueError("--body must be a JSON object")
    code, obj = ROUTER.dispatch(route, RouteRequest(method, path, query, body, {}, authed=True))
    if code >= 400:
        raise CommandFailed(code, obj)
    return obj


class CommandFailed(RuntimeError):
    def __init__(self, code: int, body: Any) -> None:
        super().__init__(body.get("error") if isinstance(body, Mapping) else str(body))
        self.code = code
        self.body = body


_NAME_OK = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")


def _derived_spec(pid: str, manifest: Any, reg: Any) -> dict[str, Any]:
    """The spec of a plugin without ``describe()``: ``status``, every action its card offers, and ``action`` (any action
    by name). Reading the card is this provider's first use, so the plugin is loaded here, never while listing."""
    ops: list[dict[str, Any]] = [{"name": "status", "summary": "the plugin's status and card", "readOnly": True,
                                  "params": []}]
    try:
        card = reg.describe_one(pid).get("card") or {}
    except Exception:
        card = {}
    seen = {"status", "action"}
    for item in card.get("actions") or () if isinstance(card, Mapping) else ():
        name = str(item.get("action") or "").strip() if isinstance(item, Mapping) else ""
        if not name or name in seen or not set(name.lower()) <= _NAME_OK:
            continue
        seen.add(name)
        ops.append({"name": name, "summary": str(item.get("label") or f"run the {name} action"),
                    "params": [{"name": "params", "type": "json", "default": item.get("params") or {},
                                "help": "action params as a JSON object"}]})
    ops.append({"name": "action", "summary": "run any action of this plugin by name",
                "params": [{"name": "name", "type": "str", "required": True, "help": "action name"},
                           {"name": "params", "type": "json", "default": {}, "help": "action params as a JSON object"}]})
    return {"name": pid, "summary": manifest.description, "operations": ops}


def _plugin_provider(pid: str, manifest: Any) -> Provider:
    def load_spec() -> Mapping[str, Any]:
        reg = _registry()
        with reg._lock:
            rec = reg._records.get(pid)
        if rec is None:
            raise KeyError(pid)
        describe = getattr(rec.plugin, "describe", None)      # a lazy built-in answers from its static spec
        if callable(describe):
            try:
                result: Mapping[str, Any] = describe()
                return result
            except AttributeError:
                pass
        return _derived_spec(pid, manifest, reg)

    def run(op: OperationSpec, args: dict[str, Any]) -> Any:
        reg = _registry()
        spec_params = {p.name for p in op.params}
        if op.name == "status" and op.action == "status" and not spec_params:
            return reg.describe_one(pid)
        if op.name == "action" and spec_params == {"name", "params"}:        # the generic action of a derived spec
            return reg.run_action(pid, str(args["name"]), _json_object(args.get("params")))
        if spec_params == {"params"}:                                           # a card action of a derived spec
            return reg.run_action(pid, op.action, _json_object(args.get("params")))
        params = {k: v for k, v in args.items() if v is not None}
        return reg.run_action(pid, op.action, params)

    return Provider(pid, manifest.description, load_spec, run)


def _json_object(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("--params must be a JSON object")
    return raw


def providers() -> dict[str, Provider]:
    """Every provider by name, from manifests only (no plugin module is imported here)."""
    out: dict[str, Provider] = {
        CORE: Provider(CORE, CORE_SPEC["summary"], lambda: CORE_SPEC, _run_core, kind="core"),
        ROUTES: Provider(ROUTES, "every mounted plugin HTTP route, called in-process", _routes_spec, _run_route,
                         kind="routes"),
    }
    reg = _registry()
    for pid in reg.list_ids():
        with reg._lock:
            rec = reg._records.get(pid)
        if rec is not None and pid not in out:
            out[pid] = _plugin_provider(pid, rec.plugin.manifest)
    return out


# ---- argparse generation ---------------------------------------------------------------------------------------------

def _coerce_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not valid JSON: {exc}") from None


def _add_param(parser: argparse.ArgumentParser, p: ParamSpec) -> None:
    kw: dict[str, Any] = {"dest": p.name, "help": p.help or None}
    if p.type == "bool":
        kw["action"] = argparse.BooleanOptionalAction
        kw["default"] = p.default
    else:
        kw["type"] = {"str": str, "int": int, "float": float, "list": str, "json": _coerce_json}[p.type]
        if p.type == "list":
            kw["nargs"] = "*"
        if p.choices:
            kw["choices"] = list(p.choices)
        kw["default"] = p.default
        kw["metavar"] = p.name.upper()
    kw["required"] = p.required
    parser.add_argument(p.flag, **kw)


def build_provider_parser(provider: Provider, prog: str = PROG) -> argparse.ArgumentParser:
    spec = provider.spec()
    parser = argparse.ArgumentParser(prog=f"{prog} {provider.name}", description=spec.summary)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    sub = parser.add_subparsers(dest="operation", metavar="operation")
    for op in spec.operations:
        sp = sub.add_parser(op.command, help=op.summary + (" [read-only]" if op.read_only else ""),
                            description=op.summary)
        sp.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="machine-readable output")
        for p in op.params:
            _add_param(sp, p)
    return parser


def _top_help(provs: Mapping[str, Provider]) -> str:
    lines = [f"usage: {PROG} [--data DIR] [--json] <provider> <operation> [options]",
             f"       {PROG} describe [provider ...]", "", "providers:"]
    for name, p in provs.items():
        lines.append(f"  {name:<22} {(p.summary or '').splitlines()[0][:90] if p.summary else ''}")
    lines += ["", f"'{PROG} <provider> --help' lists a provider's operations (read from its spec, lazily)."]
    return "\n".join(lines)


def _emit(result: Any, as_json: bool, out: Any) -> None:
    if as_json or not isinstance(result, (dict, list)):
        print(json.dumps(result, indent=None if as_json else 2, ensure_ascii=False, default=str), file=out)
        return
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str), file=out)


def main(argv: Sequence[str] | None = None, *, out: Any = None, err: Any = None) -> int:
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = False
    while (args and args[0] in ("--data", "--json")) or (args and args[0].startswith("--data=")):
        flag = args.pop(0)
        if flag == "--json":
            as_json = True
        elif flag.startswith("--data="):
            os.environ["BOARD_DATA"] = flag.split("=", 1)[1]
        elif args:
            os.environ["BOARD_DATA"] = args.pop(0)
    if not args or args[0] in ("-h", "--help", "help"):
        print(_top_help(providers()), file=out)
        return 0 if args else 2
    name, rest = args[0], args[1:]
    provs = providers()
    if name == "describe":
        chosen = rest or list(provs)
        try:
            specs = [spec_to_dict(provs[n].spec()) for n in chosen]
        except KeyError as exc:
            return _fail(f"unknown provider: {exc.args[0]}", as_json, out, err)
        except Exception as exc:
            return _fail(f"describe failed: {type(exc).__name__}: {exc}", as_json, out, err)
        print(json.dumps({"providers": specs}, indent=2, ensure_ascii=False, default=str), file=out)
        return 0
    provider = provs.get(name)
    if provider is None:
        return _fail(f"unknown provider: {name} (try '{PROG} --help')", as_json, out, err)
    try:
        parser = build_provider_parser(provider)
    except Exception as exc:
        return _fail(f"{name}: could not read its spec: {type(exc).__name__}: {exc}", as_json, out, err)
    try:
        ns = parser.parse_args(rest)
    except SystemExit as exc:
        return int(exc.code or 0)
    as_json = as_json or bool(getattr(ns, "json", False))
    if not ns.operation:
        parser.print_help(out)
        return 2
    op = provider.spec().op(ns.operation)
    if op is None:                              # argparse only offers the spec's operations
        return _fail(f"{name}: unknown operation {ns.operation}", as_json, out, err)
    values = {p.name: getattr(ns, p.name) for p in op.params}
    try:
        result = provider.run(op, values)
    except CommandFailed as exc:
        return _fail(str(exc), as_json, out, err, code=exc.code)
    except KeyError as exc:
        return _fail(f"unknown plugin: {exc.args[0] if exc.args else ''}", as_json, out, err)
    except (ValueError, RuntimeError, FileNotFoundError, FileExistsError, PermissionError, OSError) as exc:
        return _fail(str(exc), as_json, out, err)
    _emit(result, as_json, out)
    return 0


def _fail(msg: str, as_json: bool, out: Any, err: Any, *, code: int | None = None) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": msg, **({"status": code} if code else {})}), file=out)
    else:
        print(f"{PROG}: {msg}", file=err)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

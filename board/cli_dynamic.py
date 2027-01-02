"""Lazy, descriptor-driven ``board`` CLI: one subcommand per Board and plugin function, for humans and Supervisor alike.

Every command is a small descriptor (method, path, arguments) and the parser for a group is built only when that group
is named on the command line, so ``board --help`` and ``board <group> --help`` import nothing beyond ``argparse`` and
``json``: no Board module, no plugin, no HTTP stack, no network. Plugin functions come from each plugin's own
``describe()`` card (``GET /api/plugins?id=<id>``), read only when ``board plugins <id> ...`` is asked for.

Requests go to the running Board over loopback and are signed like ``scripts/relay.py`` (``X-Board-Relay``, the key under
``<data>/runtime/relay-key`` or ``BOARD_RELAY_DRIVER_KEY``); the server alone decides what a caller may do. Every request
has a timeout, nothing here blocks on a lock held across I/O, and the only shared state is the descriptor cache, which
is guarded by a lock. The key is never printed. Exit codes: 0 ok, 1 Board refused or did not answer, 2 usage.
"""
from __future__ import annotations

import argparse
import json
import _thread as _locks      # a bare lock: importing ``threading`` costs startup time this CLI does not need
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pathlib

DEFAULT_PORT = 7820
DEFAULT_TIMEOUT_S = 15.0
MAX_RESPONSE_BYTES = 32 * 1024 * 1024       # an answer larger than this is refused, never held in memory whole
DEFAULT_VIA = "claude-desktop"
_VIA_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")

GROUP_HELP = {
    "threads": "List, read, create, message, stop and tag threads.",
    "boards": "Orchestrator boards: list, spawn, retire, and task DAGs.",
    "stats": "Usage and period statistics, health.",
    "plugins": "Plugins: list, toggle, reload, install; every plugin action as `plugins <id> <action>`.",
    "processes": "Running agents and stray dev servers.",
}
GROUPS = tuple(GROUP_HELP)


class Arg:
    """One CLI argument. ``where`` says where its value goes: the URL path, the query string or the JSON body.

    (Plain classes, not dataclasses: importing ``dataclasses`` costs more than the rest of ``--help``.)"""

    __slots__ = ("choices", "default", "flag", "help", "key", "kind", "name", "positional", "required", "where")

    def __init__(self, name: str, help: str = "", where: str = "query", key: str = "", positional: bool = False,
                 required: bool = False, flag: bool = False, choices: tuple[str, ...] = (), kind: str = "str",
                 default: Any = None) -> None:
        self.name, self.help, self.where, self.key = name, help, where, key
        self.positional, self.required, self.flag = positional, required, flag
        self.choices, self.kind, self.default = choices, kind, default   # kind: str | int | json | kv | csv | text


class Command:
    """One descriptor: a group, a name, the HTTP call it makes and its arguments."""

    __slots__ = ("args", "fixed", "group", "help", "method", "name", "path", "select")

    def __init__(self, group: str, name: str, method: str, path: str, help: str, args: tuple[Arg, ...] = (),
                 fixed: Mapping[str, Any] | None = None, select: str = "") -> None:
        self.group, self.name, self.method, self.path, self.help = group, name, method, path, help
        self.args, self.fixed, self.select = args, fixed if fixed is not None else {}, select   # path may hold {placeholders}; select: print only this key


def _thread() -> Arg:
    return Arg("thread", "Thread code (T123, ORCH) or id.", where="body", positional=True, required=True)


def _threads() -> tuple[Command, ...]:
    g = "threads"
    return (
        Command(g, "list", "GET", "/api/threads", "List threads of a tab.", (
            Arg("tab", "need, working, waiting, paused, done or all.", default="all",
                choices=("need", "working", "waiting", "paused", "done", "all")),
            Arg("tag", "Only threads with this tag."), Arg("repo", "Only threads of this repo (short name)."))),
        Command(g, "show", "GET", "/api/threads", "Show one thread.", (
            Arg("thread", "Thread code or id.", positional=True, required=True),)),
        Command(g, "new", "POST", "/api/threads/new", "Create a thread; its first run starts at once.", (
            Arg("title", "Short title.", where="body", required=True),
            Arg("message", "First message.", where="body", key="first_message", required=True, kind="text"),
            Arg("cwd", "Working folder.", where="body"), Arg("engine", "Engine to run on.", where="body"),
            Arg("size", "Size tier.", where="body"), Arg("cloud", "Run in a cloud session.", where="body", flag=True))),
        Command(g, "send", "POST", "/api/send", "Send a message to a thread (use - to read standard input).", (
            _thread(), Arg("text", "Message text, or - for standard input.", where="body", positional=True,
                           required=True, kind="text"),
            Arg("stop-order", "Send it as an order to stop.", where="body", key="stop_order", flag=True),
            Arg("why", "Why (with --stop-order).", where="body")), fixed={"by": "you"}),
        Command(g, "status", "POST", "/api/status", "Close (done) or reopen (need) a thread.", (
            _thread(), Arg("status", "done or need.", where="body", positional=True, required=True,
                           choices=("done", "need"))), fixed={"by": "you"}),
        Command(g, "stop", "POST", "/api/stop", "Stop a thread's run.", (
            _thread(), Arg("force", "Force the stop.", where="body", flag=True))),
        Command(g, "continue", "POST", "/api/continue", "Continue an idle thread.", (_thread(),)),
        Command(g, "tags", "POST", "/api/threads/tags", "Set, add or remove project tags.", (
            _thread(), Arg("action", "set, add or remove.", where="body", default="set",
                           choices=("set", "add", "remove")),
            Arg("tags", "Comma-separated tags.", where="body", required=True, kind="csv"))),
        Command(g, "control", "POST", "/api/control", "Thread control op (start, stop, hold, report, ...).", (
            Arg("op", "The control op.", where="body", positional=True, required=True),
            Arg("threads", "Comma-separated thread codes.", where="body", kind="csv"),
            Arg("json", "Extra body fields as a JSON object.", where="body", kind="json"),
            Arg("why", "Why.", where="body"))),
    )


def _boards() -> tuple[Command, ...]:
    g = "boards"
    return (
        Command(g, "list", "GET", "/api/orchestrators", "List orchestrator boards.", (
            Arg("include-retired", "0 or 1 (default 1).", key="include_retired", choices=("0", "1")),)),
        Command(g, "spawn", "POST", "/api/orchestrators/spawn", "Spawn a scoped orchestrator for some threads.", (
            Arg("threads", "Comma-separated thread codes.", where="body", key="scope_thread_ids", kind="csv"),
            Arg("summary", "What the board is for.", where="body"), Arg("engine", "Engine.", where="body"),
            Arg("model", "Model.", where="body"), Arg("cloud", "Run in the cloud.", where="body", flag=True))),
        Command(g, "retire", "POST", "/api/orchestrators/{id}/retire", "Retire an orchestrator board.", (
            Arg("id", "Orchestrator id.", where="path", positional=True, required=True),)),
        Command(g, "dag-status", "GET", "/api/dag/status", "Progress of a dispatched task DAG.", (
            Arg("dag-id", "DAG id.", key="dag_id", positional=True, required=True),)),
        Command(g, "dag-plan", "POST", "/api/dag/plan", "Preview a task DAG (JSON spec).", (
            Arg("json", "The DAG spec as a JSON object, or - for standard input.", where="body", required=True,
                kind="json"),)),
        Command(g, "dag-dispatch", "POST", "/api/dag/dispatch", "Dispatch a task DAG (JSON spec).", (
            Arg("json", "The DAG spec as a JSON object, or - for standard input.", where="body", required=True,
                kind="json"),)),
    )


def _stats() -> tuple[Command, ...]:
    g = "stats"
    window = (Arg("days", "Look back this many days.", kind="int"), Arg("from", "Start date (YYYY-MM-DD).", key="from"),
              Arg("to", "End date (YYYY-MM-DD)."))
    return (
        Command(g, "period", "GET", "/api/stats/period", "Counts for a period.", window),
        Command(g, "compare", "GET", "/api/stats/compare", "Compare a period with a baseline.",
                (*window, Arg("baseline", "Baseline id."))),
        Command(g, "baselines", "GET", "/api/stats/baselines", "Recorded baselines."),
        Command(g, "tokens", "GET", "/api/stats/tokens", "Token statistics."),
        Command(g, "usage", "GET", "/api/usage", "Usage of the engines."),
        Command(g, "health", "GET", "/api/health", "Board health."),
    )


def _processes() -> tuple[Command, ...]:
    g = "processes"
    return (
        Command(g, "running", "GET", "/api/threads", "Threads with a live run.", (
            Arg("tab", "Tab.", default="working", choices=("working",)),)),
        Command(g, "stray", "GET", "/api/update", "Stray dev servers Board found.", select="strayServers"),
        Command(g, "stop-stray", "POST", "/api/stray-servers/stop", "Stop stray dev servers."),
        Command(g, "stop-all", "POST", "/api/stop-all", "Stop every running agent."),
    )


def _plugins() -> tuple[Command, ...]:
    g = "plugins"
    return (
        Command(g, "list", "GET", "/api/plugins", "List plugins and their cards."),
        Command(g, "show", "GET", "/api/plugins", "Describe one plugin.", (
            Arg("id", "Plugin id.", positional=True, required=True),)),
        Command(g, "events", "GET", "/api/plugins/events", "Recent ingress events.", (
            Arg("id", "Only this plugin."), Arg("limit", "How many.", kind="int"))),
        Command(g, "enable", "POST", "/api/plugins/toggle", "Enable a plugin.", (
            Arg("id", "Plugin id.", where="body", positional=True, required=True),), fixed={"enabled": True}),
        Command(g, "disable", "POST", "/api/plugins/toggle", "Disable a plugin.", (
            Arg("id", "Plugin id.", where="body", positional=True, required=True),), fixed={"enabled": False}),
        Command(g, "reload", "POST", "/api/plugins/reload", "Rediscover external plugins."),
        Command(g, "install", "POST", "/api/plugins/install", "Install a plugin from a directory or .zip.", (
            Arg("source", "Directory or .zip path.", where="body", positional=True, required=True),
            Arg("force", "Overwrite.", where="body", flag=True))),
        Command(g, "run", "POST", "/api/plugins/action", "Run a plugin action with JSON params.", (
            Arg("id", "Plugin id.", where="body", positional=True, required=True),
            Arg("action", "Action name.", where="body", positional=True, required=True),
            Arg("params", "Params as a JSON object.", where="body", kind="json"))),
    )


_BUILDERS: dict[str, Callable[[], tuple[Command, ...]]] = {
    "threads": _threads, "boards": _boards, "stats": _stats, "plugins": _plugins, "processes": _processes,
}
_cache: dict[str, tuple[Command, ...]] = {}
_cache_lock = _locks.allocate_lock()


def commands(group: str) -> tuple[Command, ...]:
    """The descriptors of one group, built on first use (thread-safe; nothing is built for a group never asked for)."""
    with _cache_lock:
        if group not in _cache:
            _cache[group] = _BUILDERS[group]()
        return _cache[group]


# ---- plugin descriptors (read from a plugin's describe() card, on demand) ---------------------------------------------

def plugin_actions(described: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The actions a plugin's card offers: ``[{"action", "label", "params"}]``, malformed entries dropped."""
    card = described.get("card") if isinstance(described, Mapping) else None
    raw = card.get("actions") if isinstance(card, Mapping) else None
    out: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        name = item.get("action") if isinstance(item, Mapping) else None
        if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            params = item.get("params")
            out.append({"action": name, "label": str(item.get("label") or name),
                        "params": dict(params) if isinstance(params, Mapping) else {}})
    return out


def plugin_commands(plugin_id: str, described: Mapping[str, Any]) -> tuple[Command, ...]:
    """One descriptor per plugin action; each card parameter becomes a ``--<name>`` option (default: the card's)."""
    cmds = [Command("plugins", a["action"], "POST", "/api/plugins/action", a["label"], (
        Arg("param", "Action parameter as key=value (JSON values allowed); repeatable.", where="body",
            kind="kv"), Arg("json", "All params as a JSON object.", where="body", kind="json")),
        fixed={"id": plugin_id, "action": a["action"], "params": a["params"]}) for a in plugin_actions(described)]
    return tuple(cmds)


# ---- parsing ------------------------------------------------------------------------------------------------------

def add_args(parser: argparse.ArgumentParser, cmd: Command) -> None:
    for a in cmd.args:
        dest = a.name.replace("-", "_")
        if a.positional:
            parser.add_argument(dest, metavar=a.name, help=a.help, choices=a.choices or None)
        elif a.flag:
            parser.add_argument(f"--{a.name}", dest=dest, action="store_true", help=a.help)
        elif a.kind == "kv":
            parser.add_argument(f"--{a.name}", dest=dest, action="append", metavar="KEY=VALUE", help=a.help)
        else:
            parser.add_argument(f"--{a.name}", dest=dest, default=a.default, choices=a.choices or None,
                                required=a.required, help=a.help + (f" (default {a.default})" if a.default else ""))


def _read_stdin() -> str:
    return sys.stdin.buffer.read().decode("utf-8-sig")


class UsageError(ValueError):
    pass


def _convert(a: Arg, value: Any) -> Any:
    if a.kind == "int":
        try:
            return int(value)
        except (TypeError, ValueError):
            raise UsageError(f"--{a.name} must be an integer") from None
    if a.kind == "csv":
        return [p.strip() for p in str(value).split(",") if p.strip()]
    if a.kind == "text":
        text = _read_stdin().rstrip("\r\n") if value == "-" else str(value)
        if value == "-" and not text.strip():
            raise UsageError("standard input held no text")
        return text
    if a.kind == "json":
        try:
            obj = json.loads(_read_stdin() if value == "-" else str(value))
        except ValueError as exc:
            raise UsageError(f"--{a.name} is not JSON: {exc}") from None
        if not isinstance(obj, dict):
            raise UsageError(f"--{a.name} must be a JSON object")
        return obj
    if a.kind == "kv":
        out: dict[str, Any] = {}
        for pair in value:
            key, sep, raw = str(pair).partition("=")
            if not sep or not _KEY_RE.fullmatch(key):
                raise UsageError(f"--{a.name} wants key=value, got {pair!r}")
            try:
                out[key] = json.loads(raw)
            except ValueError:
                out[key] = raw
        return out
    return value


def build_request(cmd: Command, ns: argparse.Namespace) -> tuple[str, str, dict[str, Any]]:
    """Turn parsed arguments into ``(method, path-with-query, body)``. Raises :class:`UsageError`."""
    from urllib.parse import quote, urlencode

    path, query, body = cmd.path, {}, {k: (dict(v) if isinstance(v, dict) else v) for k, v in cmd.fixed.items()}
    for a in cmd.args:
        value = getattr(ns, a.name.replace("-", "_"), None)
        if value is None or value is False or value == "" or (isinstance(value, list) and not value):
            continue
        value = _convert(a, value)
        wire = a.key or a.name
        if a.where == "path":
            if not _ID_RE.fullmatch(str(value)):
                raise UsageError(f"{a.name} has characters an id may not have")
            path = path.replace("{" + wire + "}", quote(str(value), safe=""))
        elif a.kind == "kv" or (a.kind == "json" and a.name == "json" and "params" in body):
            body["params"] = {**body.get("params", {}), **value}       # plugin action parameters
        elif a.kind == "json" and a.name == "json":
            body.update(value)                                          # the whole body (or extra fields) as JSON
        elif a.where == "body":
            body[wire] = value
        else:
            query[wire] = value
    if query:
        path += "?" + urlencode(query)
    return cmd.method, path, body


# ---- transport ----------------------------------------------------------------------------------------------------

class Target:
    """Where and as whom to call the board."""

    __slots__ = ("data", "port", "timeout", "via")

    def __init__(self, port: int, data: pathlib.Path, via: str, timeout: float) -> None:
        self.port, self.data, self.via, self.timeout = port, data, via, timeout


def _default_data() -> pathlib.Path:
    import pathlib

    return pathlib.Path(os.environ.get("BOARD_DATA") or pathlib.Path(__file__).resolve().parent.parent / "data")


def _secret(target: Target) -> str:
    import hashlib
    import hmac

    own = os.environ.get("BOARD_RELAY_DRIVER_KEY", "").strip()
    if own:
        return own
    key_file = target.data / "runtime" / "relay-key"
    try:
        master = key_file.read_text(encoding="utf-8").strip()
    except OSError:
        raise OSError("no relay key found: start the board, or pass --data / set BOARD_DATA") from None
    return hmac.new(master.encode(), b"relay-driver:" + target.via.encode(), hashlib.sha256).hexdigest()


def send(target: Target, method: str, path: str, body: Mapping[str, Any]) -> tuple[int, str]:
    """One signed request to the running Board. Returns ``(status, text)``; never raises for an HTTP or network error."""
    import hashlib
    import hmac
    import secrets
    import time
    import http.client
    import urllib.error
    import urllib.request

    try:
        secret = _secret(target)
    except OSError as exc:
        return 0, str(exc)
    raw = b"" if method == "GET" else json.dumps(body).encode("utf-8")
    stamp, nonce = str(int(time.time())), secrets.token_hex(8)
    text = "\n".join(["v1", target.via, stamp, nonce, method, path, hashlib.sha256(raw).hexdigest()]).encode()
    sig = f"v1.{target.via}.{stamp}.{nonce}.{hmac.new(secret.encode(), text, hashlib.sha256).hexdigest()}"
    origin = f"http://127.0.0.1:{target.port}"
    headers = {"X-Board-Relay": sig}
    if method != "GET":
        headers.update({"Content-Type": "application/json", "Origin": origin})
    req = urllib.request.Request(origin + path, data=None if method == "GET" else raw, method=method, headers=headers)  # noqa: S310
    class _Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args: Any, **kwargs: Any) -> None:      # the signed header goes to one address only
            return None

    # No proxy (a proxy variable must never see a loopback call or its signature) and no redirect.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Stay)
    try:
        with opener.open(req, timeout=target.timeout) as r:
            data = r.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                return 0, f"the board's answer is larger than {MAX_RESPONSE_BYTES // (1024 * 1024)} MiB: refused"
            declared = r.headers.get("Content-Length")
            if declared is not None and declared.isdigit() and len(data) < int(declared):
                return 0, f"the board does not answer on port {target.port}: the answer was cut off"
            return r.status, data.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.read(MAX_RESPONSE_BYTES).decode("utf-8", "replace")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return 0, f"the board does not answer on port {target.port}: {type(exc).__name__}"


def _render(text: str, *, select: str, compact: bool) -> str:
    try:
        obj = json.loads(text)
    except ValueError:
        return text
    if select and isinstance(obj, dict):
        obj = obj.get(select)
    return json.dumps(obj, ensure_ascii=False, **({"separators": (",", ":")} if compact else {"indent": 2}))


# ---- entry point --------------------------------------------------------------------------------------------------

def _root_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="board", description="Board CLI: every Board and plugin function as a subcommand. Answers are JSON.")
    p.add_argument("--port", type=int, default=None, help="Board port (default BOARD_PORT or 7820).")
    p.add_argument("--data", default=None, help="Board data folder (default BOARD_DATA).")
    p.add_argument("--via", default=DEFAULT_VIA, help="Who relays (lowercase letters, digits, dashes).")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="Seconds to wait for the board.")
    p.add_argument("--compact", action="store_true", help="One-line JSON output.")
    sub = p.add_subparsers(dest="group", metavar="GROUP")
    for name, text in GROUP_HELP.items():
        sub.add_parser(name, help=text, add_help=False)
    return p


def _group_parser(group: str) -> tuple[argparse.ArgumentParser, dict[str, Command]]:
    p = argparse.ArgumentParser(prog=f"board {group}", description=GROUP_HELP[group])
    sub = p.add_subparsers(dest="command", metavar="COMMAND")
    table: dict[str, Command] = {}
    for cmd in commands(group):
        table[cmd.name] = cmd
        add_args(sub.add_parser(cmd.name, help=cmd.help, description=cmd.help), cmd)
    return p, table


def _split_globals(argv: list[str]) -> tuple[list[str], list[str]]:
    """Split the global options (before the group) from the rest, so a group's parser never imports anything."""
    with_value = {"--port", "--data", "--via", "--timeout"}
    head: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in with_value and i + 1 < len(argv):
            head += argv[i:i + 2]
            i += 2
        elif tok.split("=", 1)[0] in with_value or tok == "--compact":
            head.append(tok)
            i += 1
        else:
            break
    return head, argv[i:]


def _dynamic_plugin(target: Target, plugin_id: str, rest: list[str], compact: bool) -> int:
    if not _ID_RE.fullmatch(plugin_id):
        print(f"board plugins: unknown command or plugin id: {plugin_id!r}", file=sys.stderr)
        return 2
    status, text = send(target, "GET", "/api/plugins?id=" + plugin_id, {})
    if status != 200:
        print(f"board plugins: cannot describe {plugin_id}: {text if status == 0 else f'HTTP {status}'}", file=sys.stderr)
        return 1
    try:
        described = json.loads(text).get("plugin") or {}
    except ValueError:
        described = {}
    cmds = {c.name: c for c in plugin_commands(plugin_id, described)}
    p = argparse.ArgumentParser(prog=f"board plugins {plugin_id}", description=str(described.get("description") or ""))
    sub = p.add_subparsers(dest="command", metavar="ACTION")
    for c in cmds.values():
        add_args(sub.add_parser(c.name, help=c.help), c)
    ns = p.parse_args(rest)
    if not ns.command:
        p.print_help()
        return 2
    return _execute(target, cmds[ns.command], ns, compact)


def _execute(target: Target, cmd: Command, ns: argparse.Namespace, compact: bool) -> int:
    try:
        method, path, body = build_request(cmd, ns)
    except UsageError as exc:
        print(f"board {cmd.group} {cmd.name}: {exc}", file=sys.stderr)
        return 2
    _utf8_streams()
    status, text = send(target, method, path, body)
    if 200 <= status < 300:
        print(_render(text, select=cmd.select, compact=compact))
        return 0
    print(text if status == 0 else f"HTTP {status}: {text}", file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    head, rest = _split_globals(args)
    root = _root_parser()
    if not rest or rest[0] in ("-h", "--help"):
        root.parse_args([*head, "--help"])                  # prints the help and exits 0 (or the usage error, 2)
    ns = root.parse_args([*head, rest[0]])                  # validates the global options; an unknown group exits 2
    group, tail = ns.group, rest[1:]
    if not _VIA_RE.fullmatch(ns.via):
        print("--via is lowercase letters, digits and dashes (at most 32)", file=sys.stderr)
        return 2
    parser, table = _group_parser(group)
    if group == "plugins" and tail and not tail[0].startswith("-") and tail[0] not in table:
        target = _target(ns)
        return 2 if target is None else _dynamic_plugin(target, tail[0], tail[1:], ns.compact)
    opts = parser.parse_args(tail)
    if not opts.command:
        parser.print_help()
        return 2
    target = _target(ns)
    return 2 if target is None else _execute(target, table[opts.command], opts, ns.compact)


def _target(ns: argparse.Namespace) -> Target | None:
    """Where to call the board, or None (after saying why on stderr) when a port or timeout is not usable."""
    import pathlib

    try:
        port = ns.port if ns.port is not None else int(os.environ.get("BOARD_PORT") or DEFAULT_PORT)
    except ValueError:
        print("BOARD_PORT is not a number", file=sys.stderr)
        return None
    if not 1 <= port <= 65535:
        print(f"the port must be between 1 and 65535, got {port}", file=sys.stderr)
        return None
    if not 0 < ns.timeout <= 3600:                  # also refuses nan
        print("--timeout is a number of seconds between 0 and 3600", file=sys.stderr)
        return None
    data = pathlib.Path(ns.data) if ns.data else _default_data()
    return Target(port=port, data=data, via=ns.via, timeout=ns.timeout)


def _utf8_streams() -> None:
    """Answers are JSON with real characters: a pipe (the Supervisor, a script) gets UTF-8 whatever the console's code
    page; a terminal that cannot show a character gets a replacement instead of a crash."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(errors="replace") if stream.isatty() else reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


if __name__ == "__main__":
    sys.exit(main())

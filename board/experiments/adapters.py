"""Plugin-ready dispatch adapters: run experiment arms as DAGs on any Board over HTTP, or across federated boards.

The experiment engine never imports the orchestration or surface layers (tests/test_layers.py). It talks to a board only
through its public HTTP API, so this module (and board/experiments as a whole) can move into a standalone plugin:

  ExperimentDispatchAdapter   the protocol the runner drives: build_arm_dag, dispatch_arm, collect_arm_results
  HttpDagAdapter              one board: POST /api/dag/dispatch, or /api/threads/new per wave when that route is absent
  FederatedExperimentAdapter  arms on several boards: through a master's /api/dag/dispatch with target_board, or one
                              HttpDagAdapter per arm (isolated fleet boards), with per-arm receipts and spend
  ExperimentPluginBridge      a BoardPlugin-shaped facade (manifest_dict, handle_action) without importing board.plugins

Fail closed: a loopback URL on a production port (7820 Main, 7821 Staging) is refused unless allow_live_board=True.
A POST is never sent without a session cookie or a relay signature.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import http.cookies
import json
import pathlib
import secrets
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable

from .. import fence
from .spec import ExperimentSpec, SpecError, compute_arm_summary, generate_ablation_specs, spec_from_dict, validate_spec

PRODUCTION_PORTS = frozenset({7820, 7821})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0", "[::1]"})  # noqa: S104 - names hosts to refuse, binds nothing
RELAY_HEADER = "X-Board-Relay"
DAG_PATH = "/api/dag/dispatch"
NEW_THREAD_PATH = "/api/threads/new"
START_WHEN_PATH = "/api/threads/start-when"
FALLBACK_HOLD_S = 86400           # the threads/new fallback holds its first wave this long at most (until its commit)
FALLBACK_MAX_CONDS = 10           # a thread waits on at most this many (board/startwhen.py MAX_CONDS)
_BUSY_MESSAGE_STATES = frozenset({"queued", "running", "steering", "intake", "pending"})
_FINAL_MESSAGE_STATES = frozenset({"answered", "failed"})
_ARM_KEYS = ("engine", "model", "effort", "size", "cloud")
_REMOTE_TEXT_LIMIT = 400

Evaluator = Callable[[dict[str, Any], dict[str, Any], list[dict[str, Any]]], bool]


class AdapterError(RuntimeError):
    """A dispatch adapter refused a target or a board answered with an error."""


def _remote_text(text: object, limit: int = _REMOTE_TEXT_LIMIT) -> str:
    """Text a remote board wrote, cut short and with fence lookalikes removed before it is stored or shown."""
    return fence.clean(str(text if text is not None else ""), fence.new_marker())[:limit]


def check_target_url(url: str, *, allow_live_board: bool = False) -> tuple[str, str, int]:
    """(scheme, host, port) of a board base URL; refuses a loopback production port unless explicitly allowed."""
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise AdapterError(f"board URL must be http(s)://host[:port]: {url!r}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    host = parsed.hostname
    if host.lower() in LOOPBACK_HOSTS and port in PRODUCTION_PORTS and not allow_live_board:
        raise AdapterError(
            f"refusing production board port {port} on {host}: experiments run on isolated boards "
            "(pass allow_live_board=True to target a live board on purpose)"
        )
    return parsed.scheme, host, port


@runtime_checkable
class ExperimentDispatchAdapter(Protocol):
    """What the DAG runner needs from a board (or a set of boards): plan an arm, start it, read its results."""

    adapter_name: str

    def build_arm_dag(
        self, spec: ExperimentSpec, arm_name: str, arm_cfg: dict[str, Any], tasks: list[dict[str, Any]]
    ) -> dict[str, Any]: ...

    def dispatch_arm(self, dag_payload: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]: ...

    def collect_arm_results(self, dispatch_receipt: dict[str, Any], *, timeout_s: float = 600.0) -> list[dict[str, Any]]: ...


def _task_id(task: dict[str, Any], index: int) -> str:
    return str(task.get("id") or f"task-{index + 1}")


def _task_prompt(task: dict[str, Any]) -> str:
    return str(task.get("prompt") or task.get("first_message") or task.get("goal") or task.get("title") or "").strip()


def _render_prompt(arm_cfg: dict[str, Any], task: dict[str, Any]) -> str:
    prompt = _task_prompt(task)
    template = arm_cfg.get("prompt_template")
    if isinstance(template, str) and template.strip():
        try:
            prompt = template.format(prompt=prompt, task=task.get("id", ""), title=task.get("title", ""))
        except (KeyError, IndexError, ValueError) as exc:
            raise AdapterError(f"prompt_template cannot be rendered: {exc}") from None
    prefix = arm_cfg.get("prompt_prefix")
    if isinstance(prefix, str) and prefix.strip():
        prompt = f"{prefix.strip()}\n\n{prompt}"
    return prompt


def _waves(task_ids: list[str], deps: dict[str, list[str]], max_width: int) -> dict[str, int]:
    """Topological wave of each task (Kahn levels); tasks without edges are staggered max_width per wave."""
    level: dict[str, int] = {}
    remaining = set(task_ids)
    while remaining:
        ready = [t for t in task_ids if t in remaining and all(d in level for d in deps.get(t, []))]
        if not ready:
            raise AdapterError(f"task dependencies form a cycle among {sorted(remaining)}")
        for t in ready:
            level[t] = max((level[d] + 1 for d in deps.get(t, [])), default=0)
            remaining.discard(t)
    if max_width > 0:
        # Stagger: no wave holds more than max_width nodes; overflow moves to later waves (edges stay satisfied).
        counts: dict[int, int] = {}
        for t in task_ids:
            w = max([level[t]] + [level[d] + 1 for d in deps.get(t, [])])
            while counts.get(w, 0) >= max_width:
                w += 1
            level[t] = w
            counts[w] = counts.get(w, 0) + 1
    return level


def build_dag_payload(
    spec: ExperimentSpec,
    arm_name: str,
    arm_cfg: dict[str, Any],
    tasks: list[dict[str, Any]],
    *,
    target_board: str = "",
    federated_boards: list[str] | None = None,
) -> dict[str, Any]:
    """A POST /api/dag/dispatch payload for one arm: one node per task carrying the arm's engine settings."""
    if arm_name not in spec.arms:
        raise AdapterError(f"unknown arm {arm_name!r}")
    ids = [_task_id(t, i) for i, t in enumerate(tasks)]
    if len(set(ids)) != len(ids):
        raise AdapterError("task ids must be unique")
    deps: dict[str, list[str]] = {}
    for tid, task in zip(ids, tasks, strict=True):
        raw = task.get("depends_on") or []
        dlist = [str(d) for d in raw] if isinstance(raw, list) else [str(raw)]
        unknown = [d for d in dlist if d not in ids]
        if unknown:
            raise AdapterError(f"task {tid!r} depends on unknown task(s) {unknown}")
        deps[tid] = dlist
    width_raw = arm_cfg.get("max_wave_width", spec.workload.get("max_wave_width", 0))
    max_width = int(width_raw) if isinstance(width_raw, int) and not isinstance(width_raw, bool) else 0
    waves = _waves(ids, deps, max_width)
    nodes: list[dict[str, Any]] = []
    for tid, task in zip(ids, tasks, strict=True):
        node: dict[str, Any] = {
            "id": f"{arm_name}:{tid}",
            "task_id": tid,
            "title": f"{spec.id} {arm_name} {task.get('title') or tid}"[:120],
            "goal": str(task.get("goal") or task.get("title") or tid),
            "first_message": _render_prompt(arm_cfg, task),
            "depends_on": [f"{arm_name}:{d}" for d in deps[tid]],
            "wave": waves[tid],
        }
        for key in _ARM_KEYS:
            if key in arm_cfg:
                node[key] = arm_cfg[key]
        node["cloud"] = bool(arm_cfg.get("cloud", False))
        node["where"] = "cloud" if node["cloud"] else "local"
        # where the node works: the task's own folder wins, else its repository, else the arm's; a cloud node needs a
        # repository (board/dag_dispatch.py refuses one without), so the task's repo must reach the node
        if task.get("cwd"):
            node["cwd"] = str(task["cwd"])
            node.pop("repo", None)
        else:
            repo = task.get("repo") or arm_cfg.get("repo")
            if repo:
                if not isinstance(repo, str):
                    raise AdapterError(f"task {tid!r}: repo is a GitHub repository (owner/name)")
                node["repo"] = repo.strip()
        repos = task.get("repos") if task.get("repos") is not None else arm_cfg.get("repos")
        if repos is not None:
            if not (isinstance(repos, list) and all(isinstance(r, str) for r in repos)):
                raise AdapterError(f"task {tid!r}: repos is a list of GitHub repositories")
            node["repos"] = [r.strip() for r in repos if r.strip()]
        nodes.append(node)
    nodes.sort(key=lambda n: (n["wave"], ids.index(n["task_id"])))
    payload: dict[str, Any] = {
        "experiment": spec.id,
        "arm": arm_name,
        "design": spec.design,
        "max_wave_width": max_width,
        "waves": (max(waves.values()) + 1) if waves else 0,
        "nodes": nodes,
    }
    target = str(arm_cfg.get("target_board") or target_board or "").strip()
    if target:
        payload["target_board"] = target
    boards = federated_boards if federated_boards is not None else arm_cfg.get("federated_boards")
    if isinstance(boards, list) and boards:
        payload["federated_boards"] = [str(b) for b in boards]
    return payload


def default_evaluator(task: dict[str, Any], thread: dict[str, Any], messages: list[dict[str, Any]]) -> bool:
    """Deterministic grade: the last agent turn answered and the thread reported its goal reached (or the task's
    expect_contains text is in that answer)."""
    turns = [m for m in messages if not m.get("review") and m.get("state") in _FINAL_MESSAGE_STATES]
    if not turns or turns[-1].get("state") != "answered":
        return False
    answer = str(turns[-1].get("answer") or "")
    expect = task.get("expect_contains")
    if isinstance(expect, str) and expect:
        return expect in answer
    return bool(thread.get("claimsDone") or thread.get("complete") or "GOAL REACHED: yes" in answer)


class HttpDagAdapter:
    """Run an arm on one board over its HTTP API (stdlib only): session cookie or X-Board-Relay signing."""

    adapter_name = "http-dag"

    def __init__(
        self,
        base_url: str,
        *,
        allow_live_board: bool = False,
        relay_via: str = "",
        relay_key_file: str | pathlib.Path | None = None,
        driver_key: str = "",
        evaluator: Evaluator | None = None,
        target_board: str = "",
        federated_boards: list[str] | None = None,
        poll_interval_s: float = 0.5,
        request_timeout_s: float = 20.0,
        name: str = "",
        use_cookie: bool = True,
    ) -> None:
        self.use_cookie = use_cookie
        self.base_url = base_url.rstrip("/")
        self.allow_live_board = allow_live_board
        if self.base_url:
            check_target_url(self.base_url, allow_live_board=allow_live_board)
        self.relay_via = relay_via.strip()
        self._driver_key = driver_key.strip()
        if relay_key_file and not self._driver_key:
            master = pathlib.Path(relay_key_file).read_text(encoding="utf-8").strip()
            if len(master) < 32:
                raise AdapterError("relay key file holds no usable key")
            if not self.relay_via:
                raise AdapterError("relay_key_file needs relay_via (the driver name the key is derived for)")
            self._driver_key = hmac.new(master.encode(), b"relay-driver:" + self.relay_via.encode(), hashlib.sha256).hexdigest()
        if self._driver_key and not self.relay_via:
            raise AdapterError("driver_key needs relay_via")
        self.evaluator = evaluator or default_evaluator
        self.target_board = target_board
        self.federated_boards = list(federated_boards or [])
        self.poll_interval_s = poll_interval_s
        self.request_timeout_s = request_timeout_s
        self.name = name or self.base_url
        self._cookies: dict[str, str] = {}
        self._lock = threading.Lock()
        self.requests_sent = 0

    # -- HTTP -----------------------------------------------------------------------------------------------------
    def _conn(self, url: str) -> tuple[http.client.HTTPConnection, str]:
        scheme, host, port = check_target_url(url, allow_live_board=self.allow_live_board)
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        return cls(host, port, timeout=self.request_timeout_s), f"{scheme}://{host}:{port}"

    def _cookie(self, url: str) -> str:
        if not self.use_cookie:
            return ""
        with self._lock:
            if url in self._cookies:
                return self._cookies[url]
        conn, origin = self._conn(url)
        port = check_target_url(url, allow_live_board=self.allow_live_board)[2]
        value = ""
        try:
            conn.request("GET", "/", headers={"Origin": origin})
            resp = conn.getresponse()
            resp.read(65536)
            jar: http.cookies.SimpleCookie = http.cookies.SimpleCookie()
            for hdr in resp.headers.get_all("Set-Cookie") or []:
                try:
                    jar.load(hdr)
                except http.cookies.CookieError:
                    continue
            name = f"board_session_{port}"
            if name in jar and jar[name].value:
                value = f"{name}={jar[name].value}"
        except (OSError, http.client.HTTPException):
            value = ""
        finally:
            conn.close()
        with self._lock:
            self._cookies[url] = value
        return value

    def _relay(self, method: str, path: str, body: bytes) -> str:
        if not (self.relay_via and self._driver_key):
            return ""
        stamp, nonce = str(int(time.time())), secrets.token_hex(8)
        payload = "\n".join(["v1", self.relay_via, stamp, nonce, method.upper(), path, hashlib.sha256(body).hexdigest()])
        sig = hmac.new(self._driver_key.encode(), payload.encode(), hashlib.sha256).hexdigest()
        return f"v1.{self.relay_via}.{stamp}.{nonce}.{sig}"

    def request(self, method: str, path: str, payload: Any = None, *, url: str = "") -> tuple[int, Any]:
        """One authenticated request; (status, parsed JSON or {'raw': text})."""
        base = (url or self.base_url).rstrip("/")
        if not base:
            raise AdapterError("no board URL configured (plan-only adapter)")
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        conn, origin = self._conn(base)
        headers = {"Origin": origin, "Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        cookie = self._cookie(base)
        if cookie:
            headers["Cookie"] = cookie
        relay = self._relay(method, path, body) if (method.upper() == "POST" and not cookie) else ""
        if relay:
            headers[RELAY_HEADER] = relay
        if method.upper() == "POST" and not cookie and not relay:
            conn.close()
            raise AdapterError(f"no session cookie or relay key for {base}: refusing to send {path}")
        try:
            conn.request(method.upper(), path, body=body or None, headers=headers)
            resp = conn.getresponse()
            raw = resp.read(8 * 1024 * 1024).decode("utf-8", errors="replace")
            status = resp.status
        except (OSError, http.client.HTTPException) as exc:
            raise AdapterError(f"{method} {base}{path} failed: {type(exc).__name__}") from None
        finally:
            conn.close()
        self.requests_sent += 1
        if status == 403 and cookie and method.upper() == "POST" and self._driver_key:
            with self._lock:
                self._cookies[base] = ""
            return self.request(method, path, payload, url=base)
        try:
            data: Any = json.loads(raw) if raw.strip() else {}
        except ValueError:
            data = {"raw": _remote_text(raw)}
        return status, data

    # -- protocol -------------------------------------------------------------------------------------------------
    def build_arm_dag(
        self, spec: ExperimentSpec, arm_name: str, arm_cfg: dict[str, Any], tasks: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return build_dag_payload(
            spec, arm_name, arm_cfg, tasks, target_board=self.target_board, federated_boards=self.federated_boards or None
        )

    def dispatch_arm(self, dag_payload: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
        receipt: dict[str, Any] = {
            "adapter": self.adapter_name,
            "board": self.name,
            "arm": dag_payload.get("arm"),
            "experiment": dag_payload.get("experiment"),
            "nodes": {},
            "dispatched_at": time.time(),
        }
        if dry_run:
            return {**receipt, "dry_run": True, "route": "none", "dag": dag_payload}
        status, data = self.request("POST", DAG_PATH, dag_payload)
        if status in (404, 405):
            receipt["route"] = "threads/new"
            receipt["nodes"] = self._dispatch_by_waves(dag_payload)
            return receipt
        if status >= 400 or not isinstance(data, dict) or data.get("ok") is False:
            raise AdapterError(f"HTTP {status} from {DAG_PATH}: {_remote_text(json.dumps(data))}")
        receipt["route"] = "dag/dispatch"
        receipt["nodes"] = self._nodes_from_dag_reply(dag_payload, data)
        return receipt

    def _nodes_from_dag_reply(self, dag_payload: dict[str, Any], data: dict[str, Any]) -> dict[str, dict[str, Any]]:
        by_id = {n["id"]: n for n in dag_payload.get("nodes") or []}
        raw = data.get("nodes") if data.get("nodes") is not None else data.get("threads")
        rows: list[tuple[str, Any]] = []
        if isinstance(raw, dict):
            rows = list(raw.items())
        elif isinstance(raw, list):
            rows = [(str(r.get("id") or r.get("node") or ""), r) for r in raw if isinstance(r, dict)]
        out: dict[str, dict[str, Any]] = {}
        for node_id, val in rows:
            if node_id not in by_id:
                continue
            row = val if isinstance(val, dict) else {"thread": val}
            thread = str(row.get("thread") or row.get("thread_id") or "")
            if not thread:
                continue
            board_url = str(row.get("board_url") or "").rstrip("/")
            if board_url:
                check_target_url(board_url, allow_live_board=self.allow_live_board)
            out[node_id] = {
                "thread": thread,
                "task_id": by_id[node_id]["task_id"],
                "board": str(row.get("board") or self.name),
                "board_url": board_url,
                "engine": by_id[node_id].get("engine", ""),
            }
        missing = sorted(set(by_id) - set(out))
        if missing:
            raise AdapterError(f"{DAG_PATH} returned no thread for node(s) {missing}")
        return out

    def _dispatch_by_waves(self, dag_payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Fallback for a board without /api/dag/dispatch: /api/threads/new per node in topological order, all or
        nothing. Every node is made waiting: a depends_on edge becomes a start_when wait on the parent thread (goal
        reached); a wave with no edges into it waits for the previous wave's threads to answer (their runs ended:
        the max_wave_width stagger, on at most FALLBACK_MAX_CONDS of them); the first wave waits on a time
        FALLBACK_HOLD_S ahead, so nothing runs while the DAG is being made. Once every node is made the first wave
        is started (the commit). When a node can't be made, every node made so far is discarded (rollback) and the
        AdapterError says which; nothing of the DAG has run."""
        nodes = list(dag_payload.get("nodes") or [])
        out: dict[str, dict[str, Any]] = {}
        made: list[str] = []
        first_wave: list[str] = []
        waves = sorted({int(n.get("wave", 0)) for n in nodes})
        hold = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + FALLBACK_HOLD_S))
        prev_threads: list[str] = []
        try:
            for w in waves:
                wave_nodes = [n for n in nodes if int(n.get("wave", 0)) == w]
                created: list[str] = []
                for node in wave_nodes:
                    body: dict[str, Any] = {
                        k: node[k] for k in ("title", "goal", "first_message", "cwd", "repo", "repos", "where", *_ARM_KEYS)
                        if k in node
                    }
                    conds = [{"thread": out[d]["thread"], "is": "goal_reached"} for d in node.get("depends_on") or []]
                    if not conds and prev_threads:
                        conds = [{"thread": t, "is": "answered"} for t in prev_threads[:FALLBACK_MAX_CONDS]]
                    held = not conds
                    body["start_when"] = conds or [{"at": hold}]
                    status, data = self.request("POST", NEW_THREAD_PATH, body)
                    if status >= 400 or not isinstance(data, dict) or not data.get("thread"):
                        raise AdapterError(f"HTTP {status} from {NEW_THREAD_PATH}: {_remote_text(json.dumps(data))}")
                    tid = str(data["thread"])
                    made.append(tid)
                    if held:
                        first_wave.append(tid)
                    out[node["id"]] = {
                        "thread": tid, "task_id": node["task_id"], "board": self.name, "board_url": "",
                        "engine": node.get("engine", ""),
                    }
                    created.append(tid)
                prev_threads = created
        except AdapterError as exc:
            kept = self._rollback_threads(made)
            raise AdapterError(f"{exc}; rolled back {len(made) - len(kept)} of {len(made)} thread(s) made"
                               + (f", could not discard {', '.join(kept)}" if kept else "")) from None
        not_started = []
        for tid in first_wave:                      # the commit: the first wave starts, the rest follows by itself
            status, _data = self.request("POST", START_WHEN_PATH, {"thread": tid, "action": "start"})
            if status >= 400:
                not_started.append(tid)
        if not_started:                             # held until FALLBACK_HOLD_S passes: say so rather than hide it
            raise AdapterError(f"made every node but could not start {', '.join(not_started)}: they start by "
                               f"themselves at {hold}, or start them on the board")
        return out

    def _rollback_threads(self, tids: list[str]) -> list[str]:
        """Discard waiting threads the fallback made; the ones that could not be discarded."""
        kept = []
        for tid in tids:
            try:
                status, _data = self.request("POST", START_WHEN_PATH, {"thread": tid, "action": "discard"})
            except AdapterError:
                status = 599
            if status >= 400:
                kept.append(tid)
        return kept

    def _state(self, url: str = "") -> dict[str, Any]:
        status, data = self.request("GET", "/api/state?lazy=1", url=url)
        if status >= 400 or not isinstance(data, dict):
            raise AdapterError(f"HTTP {status} from /api/state")
        threads = data.get("threads")
        return threads if isinstance(threads, dict) else {}

    def _messages(self, tid: str, url: str = "") -> list[dict[str, Any]]:
        status, data = self.request("GET", f"/api/messages?thread={urllib.parse.quote(tid)}", url=url)
        if status >= 400 or not isinstance(data, dict):
            return []
        msgs = data.get("messages")
        return [m for m in msgs if isinstance(m, dict)] if isinstance(msgs, list) else []

    @staticmethod
    def _finished(thread: dict[str, Any], messages: list[dict[str, Any]]) -> bool:
        if thread.get("run") == "running" or thread.get("deciding"):
            return False
        if any(m.get("state") in _BUSY_MESSAGE_STATES for m in messages):
            return False
        return any(m.get("state") in _FINAL_MESSAGE_STATES and not m.get("review") for m in messages)

    def _wait_idle(self, tids: list[str], *, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            threads = self._state()
            if all(self._finished(threads.get(t) or {}, self._messages(t)) for t in tids):
                return
            time.sleep(self.poll_interval_s)
        raise AdapterError(f"wave threads {tids} did not finish within {timeout_s}s")

    def collect_arm_results(self, dispatch_receipt: dict[str, Any], *, timeout_s: float = 600.0) -> list[dict[str, Any]]:
        """Poll the board(s) until every node's thread finished (or timeout) and harvest one result per task."""
        if dispatch_receipt.get("dry_run"):
            return []
        nodes: dict[str, dict[str, Any]] = dispatch_receipt.get("nodes") or {}
        tasks = {str(t.get("id")): t for t in dispatch_receipt.get("tasks") or [] if isinstance(t, dict)}
        deadline = time.monotonic() + timeout_s
        results: dict[str, dict[str, Any]] = {}
        while True:
            urls = {n.get("board_url") or "" for n in nodes.values()}
            states = {u: self._state(u) for u in urls}
            for node_id, node in nodes.items():
                if node_id in results:
                    continue
                url = node.get("board_url") or ""
                thread = states[url].get(node["thread"]) or {}
                msgs = self._messages(node["thread"], url) if thread else []
                if thread and self._finished(thread, msgs):
                    results[node_id] = self._harvest(node, thread, msgs, tasks.get(node["task_id"], {}))
            if len(results) == len(nodes) or time.monotonic() >= deadline:
                break
            time.sleep(self.poll_interval_s)
        out: list[dict[str, Any]] = []
        for node_id, node in nodes.items():
            out.append(results.get(node_id) or {
                "task_id": node["task_id"], "thread_id": node["thread"], "board": node.get("board", self.name),
                "status": "timeout", "passed": False, "lost": True, "turns": 0, "decisions": 0,
                "latency_s": None, "cost_usd": 0.0, "tokens": 0, "served_model": "", "effort": "",
                "engine": node.get("engine", ""),
            })
        return out

    def _harvest(
        self, node: dict[str, Any], thread: dict[str, Any], messages: list[dict[str, Any]], task: dict[str, Any]
    ) -> dict[str, Any]:
        turns = [m for m in messages if not m.get("review") and m.get("state") in _FINAL_MESSAGE_STATES]
        started = thread.get("firstStartedAt") or thread.get("requestedAt")
        ended = thread.get("lastRunEndedAt")
        latency = round(float(ended) - float(started), 3) if isinstance(started, (int, float)) and isinstance(ended, (int, float)) else None
        cost = 0.0
        for m in turns:
            v = m.get("runCost") if isinstance(m.get("runCost"), (int, float)) else m.get("cost")
            cost += float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
        msg_tokens = sum(int(m["tokens"]) for m in turns if isinstance(m.get("tokens"), int))
        tokens = msg_tokens or int(thread.get("tokens") or 0) or int(thread.get("lastContextTokens") or 0)
        try:
            passed = bool(self.evaluator(task, thread, messages))
        except Exception as exc:
            passed = False
            thread = {**thread, "_evaluator_error": type(exc).__name__}
        last_state = turns[-1].get("state") if turns else ""
        return {
            "task_id": node["task_id"],
            "thread_id": node["thread"],
            "board": node.get("board", self.name),
            "status": "failed" if last_state == "failed" else "done",
            "passed": passed,
            "lost": False,
            "turns": len(turns),
            "decisions": len(thread.get("decisionPoints") or {}),
            "latency_s": latency,
            "cost_usd": round(cost, 6),
            "tokens": tokens,
            "served_model": str(thread.get("runnerModel") or thread.get("model") or ""),
            "effort": str(thread.get("effort") or ""),
            "engine": str(thread.get("runnerEngine") or thread.get("engine") or node.get("engine", "")),
            "answer_excerpt": _remote_text(turns[-1].get("answer") if turns else "", 240),
        }


class FederatedExperimentAdapter:
    """Arms across several boards: each arm keeps its own board, receipts and spend.

    Route 1 (master): every arm goes through one master board's /api/dag/dispatch with target_board (arm_targets[arm])
    and federated_boards set, and the master places the nodes. Route 2 (per-arm): arm_adapters maps each arm to its own
    HttpDagAdapter (for example isolated fleet boards), so arms never share a board.
    """

    adapter_name = "federated"

    def __init__(
        self,
        *,
        master: HttpDagAdapter | None = None,
        arm_targets: Mapping[str, str] | None = None,
        federated_boards: list[str] | None = None,
        arm_adapters: Mapping[str, HttpDagAdapter] | None = None,
    ) -> None:
        if (master is None) == (not arm_adapters):
            raise AdapterError("give either a master adapter or arm_adapters (one per arm), not both or neither")
        self.master = master
        self.arm_targets = dict(arm_targets or {})
        self.federated_boards = list(federated_boards or [])
        self.arm_adapters = dict(arm_adapters or {})
        self.spent_by_arm: dict[str, float] = {}
        self.receipts: dict[str, dict[str, Any]] = {}

    def adapter_for(self, arm_name: str) -> HttpDagAdapter:
        if self.master is not None:
            return self.master
        try:
            return self.arm_adapters[arm_name]
        except KeyError:
            raise AdapterError(f"no board adapter for arm {arm_name!r} (arms mapped: {sorted(self.arm_adapters)})") from None

    def build_arm_dag(
        self, spec: ExperimentSpec, arm_name: str, arm_cfg: dict[str, Any], tasks: list[dict[str, Any]]
    ) -> dict[str, Any]:
        adapter = self.adapter_for(arm_name)
        if self.master is not None:
            target = self.arm_targets.get(arm_name, "")
            if self.federated_boards and not target:
                target = self.federated_boards[list(spec.arms).index(arm_name) % len(self.federated_boards)]
            return build_dag_payload(spec, arm_name, arm_cfg, tasks, target_board=target,
                                     federated_boards=self.federated_boards or None)
        return adapter.build_arm_dag(spec, arm_name, arm_cfg, tasks)

    def dispatch_arm(self, dag_payload: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
        arm = str(dag_payload.get("arm") or "")
        receipt = self.adapter_for(arm).dispatch_arm(dag_payload, dry_run=dry_run)
        receipt = {**receipt, "federated": True, "target_board": dag_payload.get("target_board", "")}
        self.receipts[arm] = receipt
        return receipt

    def collect_arm_results(self, dispatch_receipt: dict[str, Any], *, timeout_s: float = 600.0) -> list[dict[str, Any]]:
        arm = str(dispatch_receipt.get("arm") or "")
        rows = self.adapter_for(arm).collect_arm_results(dispatch_receipt, timeout_s=timeout_s)
        self.spent_by_arm[arm] = round(self.spent_by_arm.get(arm, 0.0) + sum(float(r.get("cost_usd") or 0.0) for r in rows), 6)
        return rows


class ExperimentPluginBridge:
    """A BoardPlugin-shaped facade over the experiment engine (no import of board.plugins, so it can ship alone)."""

    plugin_id = "experiment-engine"
    version = "1.0.0"

    def __init__(self, adapter: ExperimentDispatchAdapter | None = None) -> None:
        self.adapter = adapter

    def manifest_dict(self) -> dict[str, Any]:
        return {
            "id": self.plugin_id,
            "name": "Experiment engine",
            "version": self.version,
            "description": "Runs experiment arms as DAGs on local or federated boards and writes ablation specs.",
            "capabilities": ["experiments.dag", "experiments.federated", "experiments.ablation"],
            "permissions": [],
            "tick_interval_s": 60.0,
        }

    def handle_action(self, *args: Any) -> dict[str, Any]:
        """handle_action(action, params), or handle_action(ctx, action, params) as BoardPlugin calls it."""
        if len(args) == 3:
            _ctx, action, params = args
        elif len(args) == 2:
            action, params = args
        else:
            raise ValueError("handle_action takes (action, params) or (ctx, action, params)")
        params = dict(params or {})
        if action == "check":
            spec = self._spec(params)
            errs = validate_spec(spec)
            return {"ok": not errs, "id": spec.id, "design": spec.design, "errors": errs}
        if action == "plan_dag":
            spec = self._spec(params)
            errs = validate_spec(spec)
            if errs:
                return {"ok": False, "errors": errs}
            tasks = list(params.get("tasks") or [])
            planner = self.adapter if self.adapter is not None else HttpDagAdapter("")
            return {"ok": True, "dags": {a: planner.build_arm_dag(spec, a, cfg, tasks) for a, cfg in spec.arms.items()}}
        if action == "ablate":
            spec = self._spec(params)
            specs = generate_ablation_specs(
                spec, winner_arm=str(params.get("winner") or ""), baseline_arm=str(params.get("baseline") or ""),
                id_prefix=str(params.get("id_prefix") or "A"),
            )
            return {"ok": True, "specs": specs}
        if action == "summary":
            return {"ok": True, "summary": compute_arm_summary(list(params.get("task_results") or []))}
        raise ValueError(f"plugin {self.plugin_id!r} does not support action {action!r}")

    @staticmethod
    def _spec(params: dict[str, Any]) -> ExperimentSpec:
        raw = params.get("spec")
        if not isinstance(raw, dict):
            raise SpecError("params.spec must be an experiment spec mapping")
        return spec_from_dict(raw)

    # No-op lifecycle so the bridge is structurally a BoardPlugin.
    def start(self, ctx: Any) -> None:
        return None

    def stop(self, ctx: Any) -> None:
        return None

    def tick(self, ctx: Any, now: float) -> dict[str, Any]:
        return {"ok": True}

    def status(self, ctx: Any) -> dict[str, Any]:
        return {"ok": True, "adapter": getattr(self.adapter, "adapter_name", "")}

    def card(self, ctx: Any) -> dict[str, Any] | None:
        return None

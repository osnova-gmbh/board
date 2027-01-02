"""Non-deterministic DAG dispatch: the orchestrator (ORCH, Super or a verified supervisor) hands the board one task graph
(10-20 small tasks with depends_on edges, at most MAX_DAG_NODES) and the board makes every node a thread at once.

- validate_and_plan checks the graph (unique ids, known dependencies, no cycle: Kahn's sort names the nodes of a
  cycle) and cuts it into parallel waves: wave 0 has no dependency, wave n depends on something in wave n-1.
  max_wave_width splits a wide wave into sequential sub-waves (a continuation sub-wave waits on the one before it).
- route_node_model picks a cheaper, faster model for small work (tiny/trivial -> haiku, small/medium -> sonnet,
  large/hierarchical -> opus) unless the node names its own model; other engines keep their default.
- assign_node_target places each node: its own target_board, else round-robin over federated_boards (or the
  federation's quota-rebalanced peer with "auto"), else this board ("local").
- dispatch_dag makes the threads through a DispatchBackend (BoardDispatchBackend: threads.new_thread with start_when
  [{"thread": <dependency's thread>, "is": dep_condition}], one Board batch, scoped orchestrators from multi_orch,
  federation.place_on_node for remote nodes). Nothing here waits: the board's own startwhen.due starts wave n+1 when
  wave n reaches its goal. The compact DAG record is kept in store.state["dags"]; dag_status reads its progress.

A DispatchBackend is the plug-in boundary: a plugin can place nodes elsewhere (another scheduler, a board that can wait
across boards) without touching the planner.

Hardening (docs/dag-hardening-audit.md maps each guard to a failure mode of the earlier GitHub Actions factory):
- all or nothing: the board's backend makes every local node held (t["dagHold"], refused by startwhen.refusal) and
  releases them in one step once the whole DAG and its batch are made; a failure on the way discards every held node,
  so no half-made DAG runs (rollback). Orchestrators are spawned after that commit and are best-effort (warnings).
- idempotent: the same spec sent again (same dag_id, or no dag_id within IDEMPOTENCY_WINDOW_S) replays the record
  instead of making a second set of threads; a rolled-back dag_id may be sent again at most MAX_DISPATCHES_PER_ID
  times, each after an exponential backoff (429 with retry_after before that).
- bounded retries: a transient backend error (OSError, TransientDispatchError) is retried NODE_ATTEMPTS times with
  capped exponential backoff and a deterministic jitter; a local retry first looks for the thread the failed attempt
  may have made, and remote placements carry a deterministic thread id, so a retry never makes a duplicate.
- restart reconciliation: reconcile() (every round of the board's loop) rolls back a dispatch a restarted or crashed
  process left half made, releases nothing it cannot account for, and applies the on_failure "cancel" policy.
- remote rollback: a remote node placed before a rollback is taken back at once (a thread.delete through the
  federation outbox) and, while its board hasn't acknowledged that, again by reconcile() with backoff.
- start bursts: startwhen.due starts at most startwhen.START_BURST threads per round, so a finished wave doesn't
  start fifty runs (and fifty cloud launches) in one instant.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Callable
from typing import Any, Protocol

from . import batches, fence, startwhen, store, textrules
from .engines.caps import ANTIGRAVITY, CLAUDE, CODEX

MAX_DAG_NODES = 50
MAX_DAGS_KEPT = 100
SIZES = ("tiny", "small", "medium", "large", "hierarchical")
COMPLEXITIES = ("trivial", "low", "normal", "high")
STRATEGIES = ("none", "single", "per_wave", "per_group")
DEP_CONDITIONS = ("goal_reached", "done")
OTHERWISE = ("ask", "discard")
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultracode")
LOCAL = "local"
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$")   # ":" for experiment arms ("arm:task")
_DAG_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,47}$")
_NODE_KEYS = {"id", "title", "first_message", "depends_on", "after", "size", "complexity", "engine", "model", "effort",
              "cloud", "cwd", "repo", "repos", "goal", "research", "orch_group", "target_board", "dep_condition",
              "otherwise", "task_id", "wave", "where"}
_DEFAULT_KEYS = {"repo", "cwd", "engine", "cloud", "effort", "dep_condition", "otherwise", "prefer_fast_models"}
ON_FAILURE = ("block", "cancel")     # a failed node: its dependents block (default), or the DAG's waiting nodes go
NODE_ATTEMPTS = 3                   # tries of one node's backend call on a transient error
RETRY_BASE_S = 0.25                 # first retry after this, doubling, capped at RETRY_MAX_S
RETRY_MAX_S = 4.0
MAX_DISPATCHES_PER_ID = 3           # a rolled-back dag_id may be sent this often in all
REDISPATCH_BACKOFF_S = 30.0         # ... each time after REDISPATCH_BACKOFF_S * 2 ** (attempts - 1)
IDEMPOTENCY_WINDOW_S = 120.0        # the same spec without a dag_id, by the same actor, in this window: a retry
ORPHAN_BACKOFF_S = 30.0             # an orphaned remote node is retired again after this, doubling
ORPHAN_BACKOFF_MAX_S = 3600.0       # ... up to this: it is retried until its board says it is gone
PENDING_LEASE_S = 900.0             # a dispatch pending longer than this is taken for crashed and rolled back
BOOT = uuid.uuid4().hex             # this process: a pending dispatch of another process was cut off by a restart
_sleep: Callable[[float], None] = time.sleep     # tests put a recorder here
_SPEC_KEYS = {"topic", "dag_id", "nodes", "defaults", "orchestrator_strategy", "federated_boards", "max_wave_width",
              "on_failure", "experiment", "arm", "design", "waves", "target_board"}   # the last five: board/experiments/adapters.py


class DagError(ValueError):
    """A DAG the board refuses, with the HTTP status the API answers (400 bad spec, 409 conflict)."""

    def __init__(self, message: str, status: int = 400, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.extra = extra


class TransientDispatchError(RuntimeError):
    """A backend error worth retrying (a peer or an API that is briefly unreachable or rate limited)."""


class DispatchBackend(Protocol):
    """Where a planned DAG's nodes become work. supports_cross_board_waits: the backend can make a node wait on a
    node of another board (the board's own backend can't: start_when names threads of this board)."""

    supports_cross_board_waits: bool

    def create_local_thread(self, node: dict[str, Any], *, dag_id: str, start_when: list[dict[str, Any]],
                            actor: str) -> str: ...

    def assign_batch(self, tids: list[str], *, topic: str, plan: str) -> str: ...

    def spawn_orchestrator(self, tids: list[str], *, summary: str, batch_id: str, actor: str) -> dict[str, Any]: ...

    def place_remote_thread(self, node: dict[str, Any], *, dag_id: str, actor: str) -> dict[str, Any]: ...

    # optional: find_local_thread(dag_id, node_id) -> str (a retry's idempotency check), commit(tids) (release
    # held nodes), rollback(tids, why) (discard held nodes). A backend without them makes nodes live at once.


# ---- planning (pure: no state is changed) ---------------------------------------------------------------------------

def _str(v: Any, what: str, *, limit: int = 0) -> str:
    if v is None:
        return ""
    if not isinstance(v, str):
        raise DagError(f"{what} must be a string")
    s = v.strip()
    if limit and len(s) > limit:
        raise DagError(f"{what} is too long (at most {limit} characters)")
    return s


def _choice(v: Any, what: str, allowed: tuple[str, ...], default: str) -> str:
    s = _str(v, what).lower() or default
    if s not in allowed:
        raise DagError(f"{what} is {', '.join(allowed)} (got {s[:40]!r})")
    return s


def _bool(v: Any, what: str, default: bool) -> bool:
    if v is None:
        return default
    if not isinstance(v, bool):
        raise DagError(f"{what} must be true or false")
    return v


def route_node_model(node: dict[str, Any], *, prefer_fast_models: bool = True) -> str:
    """The model a node starts on: its own model always wins; a Claude node with none is routed by size (tiny or
    trivial -> haiku, small/medium -> sonnet, large/hierarchical -> opus) when prefer_fast_models; '' leaves the
    engine's own default."""
    explicit = str(node.get("model") or "").strip()
    if explicit:
        return explicit
    if str(node.get("engine") or CLAUDE).lower() != CLAUDE or not prefer_fast_models:
        return ""
    size = str(node.get("size") or "small").lower()
    if size == "tiny" or str(node.get("complexity") or "").lower() == "trivial":
        return "haiku"
    if size in ("small", "medium"):
        return "sonnet"
    if size in ("large", "hierarchical"):
        return "opus"
    return ""


def assign_node_target(node: dict[str, Any], index: int, federated: list[str] | str | None,
                       auto_peer: Callable[[], str] | None = None) -> str:
    """Where a node runs: its target_board, else the index-th of federated_boards (round-robin), else the peer the
    federation picks for "auto" (quota-rebalanced; this board when none can take it), else this board."""
    own = str(node.get("target_board") or "").strip().lower()
    if own:
        return own
    if federated == "auto":
        picked = auto_peer() if auto_peer is not None else ""
        return str(picked or LOCAL).strip().lower() or LOCAL
    if isinstance(federated, list) and federated:
        return federated[index % len(federated)]
    return LOCAL


def _normalize_node(raw: Any, i: int, defaults: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise DagError(f"nodes[{i}] must be an object")
    unknown = sorted(set(raw) - _NODE_KEYS)
    if unknown:
        raise DagError(f"nodes[{i}] has unknown field(s) {', '.join(unknown)}")
    nid = _str(raw.get("id"), f"nodes[{i}].id")
    if not _ID_RE.match(nid):
        raise DagError(f"nodes[{i}].id must be 1-96 letters, digits, '.', ':', '_' or '-' (got {nid[:40]!r})")
    title = _str(raw.get("title"), f"node {nid} title", limit=120)
    first = _str(raw.get("first_message"), f"node {nid} first_message", limit=20000)
    if not title or not first:
        raise DagError(f"node {nid} needs a title and a first_message")
    deps_raw = raw.get("depends_on") if raw.get("depends_on") is not None else raw.get("after")
    if raw.get("depends_on") is not None and raw.get("after") is not None:
        raise DagError(f"node {nid}: give depends_on or after, not both")
    deps: list[str] = []
    if deps_raw is not None:
        if isinstance(deps_raw, str):
            deps_raw = [deps_raw]
        if not isinstance(deps_raw, list) or not all(isinstance(d, str) and d.strip() for d in deps_raw):
            raise DagError(f"node {nid}: depends_on is a list of node ids")
        deps = list(dict.fromkeys(d.strip() for d in deps_raw))
    if nid in deps:
        raise DagError(f"node {nid} depends on itself")
    repos = raw.get("repos")
    if repos is not None and not (isinstance(repos, list) and all(isinstance(r, str) for r in repos)):
        raise DagError(f"node {nid}: repos is a list of GitHub repositories")
    task_id = _str(raw.get("task_id"), f"node {nid} task_id", limit=96)
    where = _str(raw.get("where"), f"node {nid} where").lower()
    if where and where not in ("cloud", "local"):
        raise DagError(f"node {nid}: where is cloud or local")
    wave_hint = raw.get("wave")
    if wave_hint is not None and (isinstance(wave_hint, bool) or not isinstance(wave_hint, int) or wave_hint < 0):
        raise DagError(f"node {nid}: wave is a whole number from 0 (the board computes the waves itself)")
    cloud_default = (where == "cloud") if where and raw.get("cloud") is None else bool(defaults["cloud"])
    research = raw.get("research")
    if research is not None and not isinstance(research, bool):
        raise DagError(f"node {nid}: research is true or false")
    engine = (_str(raw.get("engine"), f"node {nid} engine") or str(defaults["engine"])).lower()
    effort = _str(raw.get("effort"), f"node {nid} effort").lower() or str(defaults["effort"])
    if effort and effort not in EFFORTS:
        raise DagError(f"node {nid}: effort is {', '.join(EFFORTS)}")
    node = {
        "id": nid,
        "title": title,
        "first_message": first,
        "depends_on": deps,
        "size": _choice(raw.get("size"), f"node {nid} size", SIZES, "small"),
        "complexity": _choice(raw.get("complexity"), f"node {nid} complexity", ("", *COMPLEXITIES), ""),
        "engine": engine,
        "model": _str(raw.get("model"), f"node {nid} model", limit=120),
        "effort": effort,
        "cloud": _bool(raw.get("cloud"), f"node {nid} cloud", cloud_default),
        "cwd": _str(raw.get("cwd"), f"node {nid} cwd", limit=500) or str(defaults["cwd"]),
        "repo": _str(raw.get("repo"), f"node {nid} repo", limit=200) or str(defaults["repo"]),
        "repos": [r.strip() for r in (repos or []) if r.strip()],
        "goal": _str(raw.get("goal"), f"node {nid} goal", limit=400),
        "research": research,
        "orch_group": _str(raw.get("orch_group"), f"node {nid} orch_group", limit=48),
        "target_board": _str(raw.get("target_board"), f"node {nid} target_board", limit=64).lower()
        or str(defaults.get("target_board") or ""),
        "task_id": task_id,
        "dep_condition": _choice(raw.get("dep_condition"), f"node {nid} dep_condition", DEP_CONDITIONS,
                                 str(defaults["dep_condition"])),
        "otherwise": _choice(raw.get("otherwise"), f"node {nid} otherwise", OTHERWISE, str(defaults["otherwise"])),
    }
    if node["cwd"] and node["repo"] and raw.get("cwd") and raw.get("repo"):
        raise DagError(f"node {nid}: give cwd (a folder) or repo (a GitHub repository), not both")
    if raw.get("cwd"):
        node["repo"] = ""                  # the node's own folder wins over the DAG's default repository
    elif raw.get("repo"):
        node["cwd"] = ""
    return node


def _defaults(raw: Any) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise DagError("defaults must be an object")
    unknown = sorted(set(raw) - _DEFAULT_KEYS)
    if unknown:
        raise DagError(f"defaults has unknown field(s) {', '.join(unknown)}")
    effort = _str(raw.get("effort"), "defaults.effort").lower()
    if effort and effort not in EFFORTS:
        raise DagError(f"defaults.effort is {', '.join(EFFORTS)}")
    return {
        "repo": _str(raw.get("repo"), "defaults.repo", limit=200),
        "cwd": _str(raw.get("cwd"), "defaults.cwd", limit=500),
        "engine": (_str(raw.get("engine"), "defaults.engine") or CLAUDE).lower(),
        "cloud": _bool(raw.get("cloud"), "defaults.cloud", True),
        "effort": effort,
        "dep_condition": _choice(raw.get("dep_condition"), "defaults.dep_condition", DEP_CONDITIONS, "goal_reached"),
        "otherwise": _choice(raw.get("otherwise"), "defaults.otherwise", OTHERWISE, "ask"),
        "prefer_fast_models": _bool(raw.get("prefer_fast_models"), "defaults.prefer_fast_models", True),
    }


def _levels(nodes: list[dict[str, Any]]) -> list[list[str]]:
    """Kahn's topological sort into levels (level n: every dependency in a level below, one in level n-1)."""
    order = [n["id"] for n in nodes]
    indeg = {nid: 0 for nid in order}
    children: dict[str, list[str]] = {nid: [] for nid in order}
    for n in nodes:
        for d in n["depends_on"]:
            indeg[n["id"]] += 1
            children[d].append(n["id"])
    level = [nid for nid in order if indeg[nid] == 0]
    out: list[list[str]] = []
    seen = 0
    while level:
        out.append(level)
        seen += len(level)
        nxt: list[str] = []
        for nid in level:
            for c in children[nid]:
                indeg[c] -= 1
                if indeg[c] == 0:
                    nxt.append(c)
        level = [nid for nid in order if nid in set(nxt)]
    if seen != len(order):
        stuck = [nid for nid in order if indeg[nid] > 0]
        raise DagError("the DAG has a cycle: " + ", ".join(stuck) + " wait on each other, so none of them could start")
    return out


def validate_and_plan(raw_spec: Any, *, supports_cross_board_waits: bool = False,
                      auto_peer: Callable[[], str] | None = None) -> dict[str, Any]:
    """Check a DAG spec and plan it: waves, each node's model and board, the start conditions between nodes. Raises
    DagError (status 400) naming what is wrong. Changes nothing."""
    if not isinstance(raw_spec, dict):
        raise DagError("the DAG is a JSON object with topic and nodes")
    unknown = sorted(set(raw_spec) - _SPEC_KEYS)
    if unknown:
        raise DagError(f"unknown field(s) {', '.join(unknown)}: a DAG takes {', '.join(sorted(_SPEC_KEYS))}")
    experiment = _str(raw_spec.get("experiment"), "experiment", limit=80)
    arm = _str(raw_spec.get("arm"), "arm", limit=80)
    _str(raw_spec.get("design"), "design", limit=80)
    waves_hint = raw_spec.get("waves")
    if waves_hint is not None and (isinstance(waves_hint, bool) or not isinstance(waves_hint, int) or waves_hint < 0):
        raise DagError("waves is a whole number (the board computes the waves itself)")
    topic = " ".join(_str(raw_spec.get("topic"), "topic", limit=120).split())
    if not topic:
        topic = f"{experiment} {arm}".strip() or "dag"
    if not topic:
        raise DagError("topic is required: it names the DAG's Board batch")
    if not batches.topic_of(topic):
        raise DagError("name the topic in plain words, not with a message's opening")
    dag_id = _str(raw_spec.get("dag_id"), "dag_id")
    if dag_id and not _DAG_ID_RE.match(dag_id):
        raise DagError("dag_id is 2-48 letters, digits, '_' or '-'")
    defaults = _defaults(raw_spec.get("defaults"))
    defaults["target_board"] = _str(raw_spec.get("target_board"), "target_board", limit=64).lower()
    if defaults["target_board"] == LOCAL:
        defaults["target_board"] = ""
    raw_nodes = raw_spec.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise DagError("nodes must be a non-empty list")
    if len(raw_nodes) > MAX_DAG_NODES:
        raise DagError(f"a DAG has at most {MAX_DAG_NODES} nodes (got {len(raw_nodes)}): split it into several DAGs")
    strategy = _choice(raw_spec.get("orchestrator_strategy"), "orchestrator_strategy", STRATEGIES, "none")
    on_failure = _choice(raw_spec.get("on_failure"), "on_failure", ON_FAILURE, "block")
    federated = raw_spec.get("federated_boards")
    if federated is not None and federated != "auto":
        if not isinstance(federated, list) or not all(isinstance(b, str) and b.strip() for b in federated):
            raise DagError('federated_boards is a list of peer board ids or "auto"')
        federated = list(dict.fromkeys(b.strip().lower() for b in federated))
    width = raw_spec.get("max_wave_width")
    if width is not None and (isinstance(width, bool) or not isinstance(width, int) or width < 0):
        raise DagError("max_wave_width is a positive whole number (0: no cap)")
    width = width or None

    nodes = [_normalize_node(r, i, defaults) for i, r in enumerate(raw_nodes)]
    ids = [n["id"] for n in nodes]
    dupes = sorted({x for x in ids if ids.count(x) > 1})
    if dupes:
        raise DagError("node ids must be unique: " + ", ".join(dupes))
    known = set(ids)
    for n in nodes:
        missing = [d for d in n["depends_on"] if d not in known]
        if missing:
            raise DagError(f"node {n['id']} depends on unknown node(s): {', '.join(missing)}")
    levels = _levels(nodes)
    by_id = {n["id"]: n for n in nodes}

    # waves: each level, cut into chunks of max_wave_width; a continuation chunk waits on the chunk before it
    waves: list[list[str]] = []
    gates: dict[str, list[str]] = {}
    for level in levels:
        step = width or len(level)
        for k in range(0, len(level), step):
            chunk = level[k:k + step]
            if k:
                for nid in chunk:
                    gates[nid] = list(waves[-1])
            waves.append(chunk)
    wave_of = {nid: w for w, chunk in enumerate(waves) for nid in chunk}

    explicit_model = {n["id"]: bool(n["model"]) for n in nodes}   # by the normalized id: a raw id may carry spaces
    rr = 0                                        # round-robin counts only the nodes that name no board of their own
    for nid in (nid for chunk in waves for nid in chunk):
        n = by_id[nid]
        n["wave"] = wave_of[nid]
        n["gate"] = gates.get(nid, [])
        n["model"] = route_node_model(n, prefer_fast_models=defaults["prefer_fast_models"])
        n["model_routed"] = not explicit_model[nid] and bool(n["model"])
        n["target"] = assign_node_target(n, rr, federated, auto_peer)
        rr += 0 if n["target_board"] else 1
        waits = list(dict.fromkeys([*n["depends_on"], *n["gate"]]))
        if len(waits) > startwhen.MAX_CONDS:
            raise DagError(f"node {nid} would wait on {len(waits)} nodes; a thread waits on at most "
                           f"{startwhen.MAX_CONDS}: add an intermediate node or raise max_wave_width")
        n["waits_on"] = waits
    if not supports_cross_board_waits:
        for n in nodes:
            crossing = [d for d in n["waits_on"] if n["target"] != LOCAL or by_id[d]["target"] != LOCAL]
            if crossing:
                raise DagError(f"node {n['id']} runs on {n['target']} and waits on {', '.join(crossing)} "
                               f"({', '.join(sorted({by_id[d]['target'] for d in crossing}))}): this board's start "
                               "conditions only wait on threads of this board. Place the chain on one board, drop "
                               "the edge, or use a backend that waits across boards")
    routing: dict[str, int] = {}
    for n in nodes:
        key = n["model"] or "default"
        routing[key] = routing.get(key, 0) + 1
    return {
        "dag_id": dag_id,
        "topic": topic,
        "defaults": defaults,
        "orchestrator_strategy": strategy,
        "on_failure": on_failure,
        "federated_boards": federated,
        "max_wave_width": width,
        "nodes": [by_id[nid] for chunk in waves for nid in chunk],
        "waves": waves,
        "routing_summary": routing,
    }


def _preview(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "total_nodes": len(plan["nodes"]),
        "waves": [{"wave": w, "nodes": list(chunk), "width": len(chunk)} for w, chunk in enumerate(plan["waves"])],
        "nodes": [{k: n[k] for k in ("id", "title", "wave", "size", "engine", "model", "target", "waits_on",
                                     "dep_condition", "orch_group", "task_id")} for n in plan["nodes"]],
        "routing_summary": plan["routing_summary"],
        "orchestrator_strategy": plan["orchestrator_strategy"],
        "on_failure": plan["on_failure"],
    }


# ---- the board's own backend ----------------------------------------------------------------------------------------

class BoardDispatchBackend:
    """Makes nodes real on this board: threads.new_thread (start_when for later waves), one batch, scoped
    orchestrators from multi_orch, and federation.place_on_node for nodes placed on a peer board."""

    supports_cross_board_waits = False

    def pick_peer(self) -> str:
        """federated_boards "auto": the federation master's quota-rebalanced peer, or this board."""
        from . import federation
        rt = federation.active_runtime()
        if rt is None or not rt.cfg.runs_master or not rt.cfg.peers:
            return LOCAL
        try:
            decision = rt.quota.select_dispatch_target(rt.cfg.peers, mirror=rt.mirror)
        except Exception:                                   # a broken digest never stops a dispatch: run it here
            return LOCAL
        return str(decision.get("board_id") or LOCAL)

    def _resolve(self, node: dict[str, Any]) -> dict[str, Any]:
        """Engine, model, folder and place of a local node, checked the way /api/threads/new checks them."""
        import pathlib

        from . import agents, cloud, threads
        cwd = node["cwd"]
        if cwd:
            # the same guards as /api/threads/new: no network path, never the running Board checkout or its data
            from .core import config
            if "\0" in cwd or config.is_unc(cwd) or config.is_unc(os.path.realpath(cwd)):
                raise DagError(f"node {node['id']}: cwd must be an existing folder on this PC (no network paths)")
            cwd, why = threads.dispatch_folder(cwd)
            if why:
                raise DagError(f"node {node['id']}: {why}")
            if not pathlib.Path(cwd).is_dir():
                raise DagError(f"node {node['id']}: cwd must be an existing folder on this PC")
        engine, model, why = agents.pick_engine(node["engine"], node["model"] or None)
        if why:
            raise DagError(f"node {node['id']}: {why}")
        repo_url = cloud.github_url(node["repo"]) if node["repo"] else ""
        if node["repo"] and not repo_url:
            raise DagError(f"node {node['id']}: repo is a GitHub repository: owner/name or its github.com address")
        extra = []
        for r in node["repos"]:
            url = cloud.github_url(r)
            if not url:
                raise DagError(f"node {node['id']}: repos is a list of GitHub repositories")
            extra.append(url)
        to_cloud, local_why = cloud.place(node["cloud"], cwd, engine, "", repo_url)
        if to_cloud:
            if engine not in (CLAUDE, CODEX, ANTIGRAVITY):
                raise DagError(f"node {node['id']}: {cloud.needs_this_pc(cwd, engine, repo_url)}")
            if not (cwd or repo_url or extra):
                raise DagError(f"node {node['id']}: a cloud node needs a GitHub repository (repo, repos or "
                               "defaults.repo), or cloud false")
            if repo_url:
                extra = [repo_url, *[x for x in extra if x != repo_url]]
        elif repo_url and not cwd:
            raise DagError(f"node {node['id']}: a repository runs in the cloud; give cwd for a thread on this PC")
        start_model = agents.claude_route("", {"id": "", "engine": engine, "model": model, "size": node["size"]}) \
            if engine == CLAUDE else ""
        from . import brief                         # (surface helper, imported here: the layers stay one-way)
        why, tuned, notes = brief.plan(engine, to_cloud, {"effort": node["effort"] or None}, start_model)
        if why:
            raise DagError(f"node {node['id']}: {why}")
        research = node["research"] if isinstance(node["research"], bool) else None
        return {"engine": engine, "model": model, "cwd": cwd, "to_cloud": to_cloud, "local_why": local_why,
                "extra": extra, "tuned": tuned, "notes": notes,
                "goal": node["goal"] or threads.goal_from(node["first_message"]), "research": research}

    def preflight(self, plan: dict[str, Any]) -> None:
        """Refuse the whole DAG before any thread is made when one local node can't be made."""
        from . import threads
        if threads.draining():
            raise DagError("this board is draining: it takes no new threads", status=409)
        for n in plan["nodes"]:
            if n["target"] == LOCAL:
                self._resolve(n)

    def find_local_thread(self, dag_id: str, node_id: str) -> str:
        """The thread an earlier try made for this node (a retry's idempotency check), or ''."""
        with store.lock:
            return next((tid for tid, t in store.state["threads"].items()
                         if isinstance(t.get("dag"), dict) and t["dag"].get("id") == dag_id
                         and t["dag"].get("node") == node_id and not t.get("discarded")), "")

    def create_local_thread(self, node: dict[str, Any], *, dag_id: str, start_when: list[dict[str, Any]],
                            actor: str) -> str:
        from . import cloud, threads
        r = self._resolve(node)
        # every node is made waiting and held (dagHold): nothing runs before the whole DAG is made (commit); a first
        # wave node waits on a time that has passed, so once released it starts at once
        raw_conds = start_when or [{"at": store.now()}]
        with store.lock:
            conds, why = startwhen.check(raw_conds)
        if why:
            raise DagError(f"node {node['id']}: {why}")
        total = int(node.get("_waves") or 0)
        first = (node["first_message"].rstrip() + f"\n\n(DAG {dag_id}, node {node['id']}, wave {node['wave'] + 1}"
                 + (f" of {total}" if total else "") + ")")

        def made(new: str) -> None:               # under the lock, before the first run
            t = store.state["threads"][new]
            t["dag"] = {"id": dag_id, "node": node["id"], "wave": node["wave"]}
            t["dagHold"] = {"dag": dag_id, "boot": BOOT, "at": time.time()}
            if r["to_cloud"]:
                cloud.set_cloud(new, True, r["extra"], None, source="default")
            else:
                t["localWhy"] = r["local_why"]

        fields: dict[str, Any] = {"size": node["size"], **r["tuned"]}
        if r["research"]:
            fields["research"] = True
        if r["notes"]:
            fields["briefNotes"] = r["notes"]
        tid = threads.new_thread(
            node["title"], r["goal"], r["cwd"], first, None, own_folder=not r["cwd"],
            request={"requestedAt": time.time(), "requestedBy": actor, "entryChannel": "dag",
                     **({"dispatchedBy": "orchestrator"} if actor == "orchestrator" else {})},
            engine=r["engine"], model=r["model"], on_created=made, cloud_launch=r["to_cloud"],
            start_when=conds, start_by=actor, start_otherwise="discard" if node["otherwise"] == "discard" else "",
            **fields)
        if not tid:
            raise DagError(f"node {node['id']}: the board refused to make its thread", status=409)
        return tid

    def assign_batch(self, tids: list[str], *, topic: str, plan: str) -> str:
        with store.lock:
            bid, why = batches.assign(tids, topic, "", plan, "the DAG dispatch")
        if why:
            raise DagError(why, status=409)
        return bid

    def commit(self, tids: list[str]) -> list[str]:
        """Release the held nodes in one step; the first wave (its time condition met) starts at the board's next
        round, at most startwhen.START_BURST at a time. Returns the threads released."""
        released = []
        with store.lock:
            for tid in tids:
                t = store.state["threads"].get(tid)
                if t is not None and t.pop("dagHold", None) is not None:
                    released.append(tid)
            first = [tid for tid in released if all(
                c.get("at") and store.ts(c["at"]) <= time.time()
                for c in (startwhen.waiting(store.state["threads"][tid]) or {}).get("conds") or [{}])]
        store.save_and_push()
        # the first wave starts now, not at the next round, within the board's start burst; the rest of it (a wide
        # wave) is started by startwhen.due in the rounds after
        startwhen.start_burst(first, "the DAG was made: its first wave starts", "dag")
        return released

    def rollback(self, tids: list[str], why: str) -> list[str]:
        """Discard held nodes that never ran (a failed or interrupted dispatch). Returns the threads discarded."""
        gone = []
        for tid in tids:
            with store.lock:
                t = store.state["threads"].get(tid)
                if t is None:
                    continue
                t.pop("dagHold", None)
            if startwhen.discard(tid, "rule", why):
                gone.append(tid)
        return gone

    def spawn_orchestrator(self, tids: list[str], *, summary: str, batch_id: str, actor: str) -> dict[str, Any]:
        from .plugins.core.orchestration import multi_orch
        return multi_orch.spawn_scoped(tids, summary=summary, batch_id=batch_id, actor=actor)

    def retire_remote(self, entry: dict[str, Any], *, why: str, attempt: int) -> bool:
        """Take back a remote node of a rolled-back DAG (federation.retire_placed: a thread.delete through the
        outbox). True once its board acknowledged it; False while it is not reached or refused (tried again)."""
        from . import federation
        try:
            outcome = federation.retire_placed(str(entry.get("board") or ""), str(entry.get("thread") or ""), why,
                                               attempt=attempt)
        except federation.PlacementError:
            return False
        return outcome == "acked"

    def place_remote_thread(self, node: dict[str, Any], *, dag_id: str, actor: str) -> dict[str, Any]:
        from . import federation
        engine = node["engine"] if node["engine"] in (CLAUDE, CODEX, ANTIGRAVITY) else ""
        text = node["first_message"].rstrip() + f"\n\n(DAG {dag_id}, node {node['id']}, placed by {actor})"
        try:                                      # a deterministic id: a retried placement is the same outbox command
            return federation.place_on_node(node["target"], node["title"], text, engine=engine,
                                            thread_id=remote_thread_id(dag_id, node["id"]))
        except federation.PlacementError as exc:
            raise DagError(f"node {node['id']}: {exc}", status=409) from exc


# ---- dispatch and status --------------------------------------------------------------------------------------------

def remote_thread_id(dag_id: str, node_id: str) -> str:
    """The id a remote node's thread gets: the same for every try of the same DAG node (idempotent placement)."""
    from . import federation
    rt = federation.active_runtime()
    board = str(rt.cfg.board_id)[:40] if rt is not None else "board"
    digest = hashlib.sha256(f"{dag_id}\0{node_id}".encode()).hexdigest()[:12]
    return f"{board}-dag-{digest}"


def _dags() -> dict[str, dict[str, Any]]:
    box = store.state.setdefault("dags", {})
    if not isinstance(box, dict):
        box = {}
        store.state["dags"] = box
    return box


def fingerprint(raw_spec: Any) -> str:
    """The spec's identity for idempotency: its canonical JSON without dag_id."""
    body = {k: v for k, v in raw_spec.items() if k != "dag_id"} if isinstance(raw_spec, dict) else raw_spec
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()


def backoff_delay(attempt: int, *, key: str = "", base: float = RETRY_BASE_S, cap: float = RETRY_MAX_S) -> float:
    """Capped exponential backoff with a deterministic jitter (from key): attempt 1 waits about base, then doubles.
    The jitter spreads retries of different nodes, so they don't hit a rate limit together (thundering herd)."""
    raw = min(cap, base * (2 ** max(0, attempt - 1)))
    jitter = int(hashlib.sha256(f"{key}:{attempt}".encode()).hexdigest()[:4], 16) / 0xFFFF   # 0..1, reproducible
    return round(raw * (0.5 + 0.5 * jitter), 4)


def _transient(exc: BaseException) -> bool:
    if isinstance(exc, (TransientDispatchError, OSError)):
        return True
    return isinstance(exc, DagError) and exc.status in (429, 502, 503, 504)


def _with_retries(what: str, call: Callable[[], Any], *, key: str,
                  recover: Callable[[], Any] | None = None) -> tuple[Any, int]:
    """call() with at most NODE_ATTEMPTS tries on a transient error; before each retry recover() may return what
    the failed try made after all (then no second one is made). (result, tries). The last error is raised."""
    tries = 0
    while True:
        tries += 1
        try:
            return call(), tries
        except Exception as exc:                  # classified right here: only a transient error is retried
            if not _transient(exc) or tries >= NODE_ATTEMPTS:
                raise
            _sleep(backoff_delay(tries, key=key))
            if recover is not None:
                found = recover()
                if found:
                    return found, tries


def _orch_groups(plan: dict[str, Any], node_to_thread: dict[str, str]) -> list[tuple[str, list[str]]]:
    """(summary label, local thread ids) for each scoped orchestrator the strategy asks for."""
    local = [n for n in plan["nodes"] if n["target"] == LOCAL and n["id"] in node_to_thread]
    strategy = plan["orchestrator_strategy"]
    if strategy == "single":
        groups = [("all waves", [node_to_thread[n["id"]] for n in local])]
    elif strategy == "per_wave":
        groups = [(f"wave {w + 1}", [node_to_thread[n["id"]] for n in local if n["wave"] == w])
                  for w in range(len(plan["waves"]))]
    elif strategy == "per_group":
        names = list(dict.fromkeys(n["orch_group"] for n in local if n["orch_group"]))
        groups = [(f"group {g}", [node_to_thread[n["id"]] for n in local if n["orch_group"] == g]) for g in names]
    else:
        groups = []
    return [(label, tids) for label, tids in groups if tids]


def _needed_orchestrators(plan: dict[str, Any]) -> int:
    fake = {n["id"]: n["id"] for n in plan["nodes"]}
    return len(_orch_groups(plan, fake))


def _replay(rec: dict[str, Any]) -> dict[str, Any]:
    """The answer to a repeated dispatch: what the first one made, from its record. Under the lock."""
    nodes = rec.get("nodes") or {}
    n2t = {nid: str(info.get("thread") or "") for nid, info in nodes.items()}
    return {"ok": True, "replayed": True, "dag_id": rec["dag_id"], "topic": rec.get("topic", ""), "dry_run": False,
            "total_nodes": len(nodes), "waves": [{"wave": w, "nodes": list(c), "width": len(c)}
                                                 for w, c in enumerate(rec.get("waves") or [])],
            "nodes": [{"id": nid, "thread": n2t[nid], "wave": info.get("wave", 0), "target": info.get("target"),
                       "model": info.get("model", "")} for nid, info in nodes.items()],
            "node_to_thread": n2t, "threads": [n2t[nid] for nid, info in nodes.items() if info.get("target") == LOCAL],
            "batch_id": rec.get("batch_id", ""), "orchestrators": [{"orch_id": o} for o in rec.get("orchestrators") or []],
            "remote_placements": [], "warnings": list(rec.get("warnings") or [])}


def _reserve(dag_id: str, given: bool, fp: str, actor: str, now_s: float) -> tuple[str, dict[str, Any] | None, int]:
    """Reserve dag_id for this dispatch, under the lock: (dag_id, a replay answer or None, attempt number). Raises
    DagError: 409 in use or being dispatched, 429 a rolled-back id sent again too soon or too often."""
    box = _dags()
    if not given:
        for rec in box.values():                 # a client retry without a dag_id: the same spec, actor, recently
            if rec.get("fingerprint") == fp and rec.get("by") == actor and not rec.get("error") \
                    and not rec.get("pending") and now_s - float(rec.get("created_s") or 0) < IDEMPOTENCY_WINDOW_S:
                return str(rec["dag_id"]), _replay(rec), 0
        return dag_id, None, 1
    found = box.get(dag_id)
    if found is None:
        return dag_id, None, 1
    rec = found
    if rec.get("pending"):
        raise DagError(f"DAG {dag_id} is being dispatched right now: wait for that answer", status=409)
    if rec.get("fingerprint") == fp and not rec.get("error"):
        return dag_id, _replay(rec), 0           # the same DAG again: the first answer, nothing new is made
    if not rec.get("rolled_back"):
        raise DagError(f"DAG {dag_id} exists already: pick another dag_id", status=409)
    attempts = int(rec.get("attempts") or 1)
    if attempts >= MAX_DISPATCHES_PER_ID:
        raise DagError(f"DAG {dag_id} was rolled back {attempts} times: fix its cause, then send it with a new "
                       "dag_id", status=429, retry_after=0)
    wait = REDISPATCH_BACKOFF_S * (2 ** (attempts - 1)) - (now_s - float(rec.get("failed_s") or 0))
    if wait > 0:
        raise DagError(f"DAG {dag_id} was rolled back {attempts} time(s): send it again in {int(wait) + 1}s",
                       status=429, retry_after=int(wait) + 1)
    return dag_id, None, attempts + 1


def dispatch_dag(raw_spec: Any, *, backend: DispatchBackend | None = None, actor: str = "user",
                 dry_run: bool = False) -> dict[str, Any]:
    """Plan and make a DAG: every node a thread (or a remote placement), later waves waiting on their dependencies
    through start_when, one batch, the strategy's scoped orchestrators. All or nothing: a failure before the commit
    discards every node made (rolled back). Raises DagError for a refused spec."""
    from .plugins.core.orchestration import multi_orch
    be: Any = backend if backend is not None else BoardDispatchBackend()
    plan = validate_and_plan(raw_spec, supports_cross_board_waits=bool(getattr(be, "supports_cross_board_waits", False)),
                             auto_peer=getattr(be, "pick_peer", None))
    fp = fingerprint(raw_spec)
    now_s = time.time()
    with store.lock:
        given = bool(plan["dag_id"])
        dag_id = plan["dag_id"] or f"dag_{uuid.uuid4().hex[:8]}"
        if dry_run:
            if given and dag_id in _dags():
                raise DagError(f"DAG {dag_id} exists already: pick another dag_id", status=409)
            replay, attempt = None, 0
        else:
            dag_id, replay, attempt = _reserve(dag_id, given, fp, actor, now_s)
        if replay is not None:
            return replay
        if not dry_run:              # reserved at once: a second dispatch with the same id is refused, not merged
            _dags()[dag_id] = {"dag_id": dag_id, "topic": plan["topic"], "created_at": store.now(), "created_s": now_s,
                               "by": actor, "pending": True, "boot": BOOT, "lease_s": now_s, "fingerprint": fp,
                               "attempts": attempt, "on_failure": plan["on_failure"], "waves": [], "nodes": {}}
        active = sum(1 for oid, r in (store.state.get("orchestrators") or {}).items()
                     if oid != multi_orch.BASE_ID and isinstance(r, dict) and r.get("status") in ("active", "draining"))
    preview = _preview(plan)
    try:
        needed = _needed_orchestrators(plan)
        if needed and active + needed > multi_orch.MAX_ACTIVE_SCOPED:
            raise DagError(f"orchestrator_strategy {plan['orchestrator_strategy']} needs {needed} scoped orchestrators "
                           f"and {active} are active already (at most {multi_orch.MAX_ACTIVE_SCOPED})", status=409)
        if dry_run:
            return {"ok": True, "dag_id": dag_id, "topic": plan["topic"], "dry_run": True, **preview,
                    "node_to_thread": {}, "threads": [], "batch_id": "", "orchestrators": [], "remote_placements": []}
        if callable(getattr(be, "preflight", None)):
            be.preflight(plan)
    except BaseException:
        if not dry_run:                # refused before anything was made: the id is free again
            with store.lock:
                _dags().pop(dag_id, None)
        raise

    node_to_thread: dict[str, str] = {}
    remote: list[dict[str, Any]] = []
    total_waves = len(plan["waves"])
    retries: dict[str, int] = {}
    error = ""
    status = 0
    find = getattr(be, "find_local_thread", None)

    def progress(nid: str, tid: str) -> None:     # kept as it goes: a crash leaves what reconcile must undo
        with store.lock:
            rec = _dags().get(dag_id)
            if rec is not None and rec.get("pending"):
                rec["nodes"][nid] = {"thread": tid, "target": by_target[nid]}
                rec["lease_s"] = time.time()

    by_target = {n["id"]: n["target"] for n in plan["nodes"]}
    try:
        for n in plan["nodes"]:                    # wave order: every dependency is made before the node waiting on it
            key = f"{dag_id}:{n['id']}"
            if n["target"] == LOCAL:
                conds = [{"thread": node_to_thread[d], "is": n["dep_condition"]} for d in n["waits_on"]]

                def make(n: dict[str, Any] = n, conds: list[dict[str, Any]] = conds) -> Any:
                    return be.create_local_thread({**n, "_waves": total_waves}, dag_id=dag_id, start_when=conds,
                                                  actor=actor)

                def again(n: dict[str, Any] = n) -> Any:     # the thread a failed try made after all
                    return find(dag_id, n["id"]) if callable(find) else ""

                tid, tries = _with_retries(f"node {n['id']}", make, key=key, recover=again)
                node_to_thread[n["id"]] = str(tid)
            else:
                def place(n: dict[str, Any] = n) -> Any:
                    return dict(be.place_remote_thread(n, dag_id=dag_id, actor=actor) or {})

                placed, tries = _with_retries(f"node {n['id']}", place, key=key)
                placed = dict(placed)
                placed.setdefault("board", n["target"])
                placed["node"] = n["id"]
                remote.append(placed)
                node_to_thread[n["id"]] = str(placed.get("thread") or "")
            if tries > 1:
                retries[n["id"]] = tries - 1
            progress(n["id"], node_to_thread[n["id"]])
    except DagError as exc:
        error, status = str(exc), exc.status
    except (ValueError, RuntimeError, OSError) as exc:
        error, status = f"{type(exc).__name__}: {exc}", 500

    local_tids = [node_to_thread[n["id"]] for n in plan["nodes"] if n["target"] == LOCAL and n["id"] in node_to_thread]
    batch_id = ""
    if local_tids and not error:
        summary = textrules.short(f"DAG {dag_id}: {len(plan['nodes'])} nodes in {total_waves} waves ("
                                  + " / ".join(str(len(w)) for w in plan["waves"]) + ")", 240)
        plan_text = "\n".join(
            f"wave {w + 1}: " + ", ".join(f"{node_to_thread.get(nid, nid)} {nid}" for nid in chunk)
            for w, chunk in enumerate(plan["waves"]))
        try:
            batch_id = be.assign_batch(local_tids, topic=plan["topic"], plan=summary + "\n" + plan_text)
        except DagError as exc:
            error, status = str(exc), exc.status
        except (ValueError, RuntimeError) as exc:
            error, status = f"{type(exc).__name__}: {exc}", 409

    rolled_back: list[str] = []
    orchestrators: list[dict[str, Any]] = []
    warnings: list[str] = []
    if error:                                      # not committed: nothing of it may run
        if local_tids and callable(getattr(be, "rollback", None)):
            rolled_back = list(be.rollback(local_tids, f"DAG {dag_id} was rolled back: {textrules.short(error, 160)}"))
    else:
        if local_tids and callable(getattr(be, "commit", None)):
            be.commit(local_tids)
        for label, tids in _orch_groups(plan, node_to_thread):   # after the commit: best-effort, never a half DAG
            try:
                orchestrators.append(be.spawn_orchestrator(
                    tids, summary=f"{plan['topic']}: DAG {dag_id} {label}", batch_id=batch_id, actor=actor))
            except (DagError, ValueError, RuntimeError, OSError) as exc:
                warnings.append(textrules.short(f"no scoped orchestrator for {label}: {exc}", 240))

    record = {
        "dag_id": dag_id, "topic": plan["topic"], "created_at": store.now(), "created_s": now_s, "by": actor,
        "fingerprint": fp, "attempts": attempt, "on_failure": plan["on_failure"],
        "strategy": plan["orchestrator_strategy"], "batch_id": batch_id,
        "waves": [list(w) for w in plan["waves"]],
        "nodes": {n["id"]: {"thread": node_to_thread.get(n["id"], ""), "wave": n["wave"], "target": n["target"],
                            "model": n["model"], "engine": n["engine"], "depends_on": list(n["depends_on"]),
                            "title": n["title"]} for n in plan["nodes"]},
        "orchestrators": [str(o.get("orch_id") or "") for o in orchestrators],
        **({"retries": retries} if retries else {}),
        **({"warnings": warnings} if warnings else {}),
    }
    if error:
        orphans = [{"board": p.get("board"), "thread": p.get("thread"), "node": p["node"]}
                   for p in remote if p.get("thread")]
        for entry in orphans:                      # best effort at once; reconcile() retries what is not gone
            _retire_one(be, dag_id, entry, time.time())
        record.update({"error": textrules.short(error, 400), "failed_s": time.time(),
                       "rolled_back": True, "rolled_back_threads": rolled_back,
                       **({"orphaned_remote": orphans} if orphans else {})})
    with store.lock:
        box = _dags()
        box[dag_id] = record
        _prune(box)
    store.log_decision({"thread": "ORCH", "decision": "dag-dispatched" if not error else "dag-dispatch-failed",
                        "source": actor, "dag_id": dag_id, "batch": batch_id,
                        "threads": [t for t in node_to_thread.values() if t],
                        "message": textrules.short(f"{plan['topic']}: {len(node_to_thread)}/{len(plan['nodes'])} "
                                                   f"nodes, {total_waves} waves" + (f"; {error}" if error else "")
                                                   + (f"; rolled back {len(rolled_back)}" if rolled_back else ""),
                                                   240)})
    store.save_and_push()
    preview["nodes"] = [{**row, "thread": node_to_thread.get(row["id"], ""),
                         **({"board": row["target"]} if row["target"] != LOCAL else {})} for row in preview["nodes"]]
    result = {"ok": not error, "dag_id": dag_id, "topic": plan["topic"], "dry_run": False, **preview,
              "node_to_thread": node_to_thread, "threads": local_tids, "batch_id": batch_id,
              "orchestrators": orchestrators, "remote_placements": remote, "warnings": warnings,
              **({"retries": retries} if retries else {})}
    if error:
        result.update({"rolled_back": rolled_back, "orphaned_remote": record.get("orphaned_remote", [])})
        raise DagError(f"DAG {dag_id} stopped after {len(node_to_thread)} of {len(plan['nodes'])} nodes and was "
                       f"rolled back ({len(rolled_back)} thread(s) discarded): {error}",
                       status=status or 500, partial=result)
    return result


def _retire_one(be: Any, dag_id: str, entry: dict[str, Any], now_s: float) -> bool:
    """One try to take back an orphaned remote node; updates entry (attempts, removed, next_s). Outside the lock."""
    attempt = int(entry.get("attempts") or 0) + 1
    gone = False
    retire = getattr(be, "retire_remote", None)
    if callable(retire):
        try:
            gone = bool(retire(entry, why=f"DAG {dag_id} was rolled back", attempt=attempt))
        except Exception as exc:                  # a peer that errors is tried again later, never raised here
            entry["last_error"] = textrules.short(f"{type(exc).__name__}: {exc}", 160)
    entry["attempts"] = attempt
    if gone:
        entry["removed"] = store.now()
        entry.pop("next_s", None)
    else:
        entry["next_s"] = now_s + min(ORPHAN_BACKOFF_MAX_S, ORPHAN_BACKOFF_S * (2 ** (attempt - 1)))
    return gone


def _terminal(rec: dict[str, Any]) -> bool:
    if any(isinstance(e, dict) and not e.get("removed") for e in rec.get("orphaned_remote") or []):
        return False                              # still taking back a remote node: kept as long as possible
    return bool(rec.get("rolled_back") or rec.get("cancelled") or rec.get("error") or rec.get("finished"))


def _prune(box: dict[str, dict[str, Any]]) -> None:
    """Keep at most MAX_DAGS_KEPT records: finished ones go first (oldest first), a pending one never. Under the lock."""
    extra = len(box) - MAX_DAGS_KEPT
    if extra <= 0:
        return
    order = sorted((k for k in box if not box[k].get("pending")),
                   key=lambda k: (not _terminal(box[k]), str(box[k].get("created_at") or "")))
    for old in order[:extra]:
        box.pop(old, None)


def _failed_state(state: str) -> bool:
    return state in ("discarded", "gone", "failed")


def reconcile(now_s: float | None = None, *, backend: Any = None) -> dict[str, Any]:
    """Every round of the board's loop (and at start): make the kept DAG records agree with the threads.
    - a dispatch left pending by another process (a restart cut it off) or past PENDING_LEASE_S: its held nodes are
      discarded and its record says it was rolled back (a crashed dispatch never half runs, its id is freed for a
      bounded re-send);
    - a held node whose DAG is not being dispatched in this process: discarded the same way (no orphan waits forever);
    - a committed DAG with on_failure "cancel" and a failed node (discarded, gone, blocked for good): every node of it
      still waiting to start is discarded, once; the record says why;
    - a DAG all of whose local nodes ended: marked finished (so it is pruned first);
    - a remote node of a rolled-back DAG (orphaned_remote) not yet gone: retired again through the backend
      (federation.retire_placed), with a doubling ORPHAN_BACKOFF_S up to ORPHAN_BACKOFF_MAX_S, until its board
      acknowledges it.
    Returns what it did."""
    now_s = time.time() if now_s is None else now_s
    be: Any = backend if backend is not None else BoardDispatchBackend()
    interrupted: dict[str, list[str]] = {}
    strays: list[str] = []
    cancels: dict[str, tuple[str, list[str]]] = {}
    orphans: list[tuple[str, dict[str, Any]]] = []
    with store.lock:
        box = _dags()
        for did, rec in box.items():               # remote nodes of a rolled-back DAG, until their boards drop them
            for entry in rec.get("orphaned_remote") or []:
                if isinstance(entry, dict) and not entry.get("removed") and now_s >= float(entry.get("next_s") or 0):
                    orphans.append((did, dict(entry)))
        live_pending = set()
        for did, rec in box.items():
            if not rec.get("pending"):
                continue
            if rec.get("boot") == BOOT and now_s - float(rec.get("lease_s") or rec.get("created_s") or now_s) \
                    < PENDING_LEASE_S:
                live_pending.add(did)
            else:
                interrupted[did] = []
        for tid, t in store.state["threads"].items():
            hold = t.get("dagHold")
            if not isinstance(hold, dict):
                continue
            did = str(hold.get("dag") or "")
            if did in interrupted:
                interrupted[did].append(tid)
            elif did not in live_pending:
                strays.append(tid)
        for did, rec in box.items():
            if rec.get("pending") or rec.get("rolled_back") or rec.get("finished"):
                continue
            views = {nid: _thread_state(store.state["threads"].get(str(info.get("thread") or "")))
                     for nid, info in (rec.get("nodes") or {}).items() if info.get("target") == LOCAL}
            threads = store.state["threads"]
            for nid, info in (rec.get("nodes") or {}).items():
                t = threads.get(str(info.get("thread") or ""))
                sw = startwhen.waiting(t)
                if sw is not None and sw.get("blocked") and not sw.get("stall"):
                    views[nid] = "failed"
            if views and all(v in ("goal_reached", "done") or _failed_state(v) for v in views.values()):
                rec["finished"] = store.now()
            if rec.get("on_failure") != "cancel" or rec.get("cancelled"):
                continue
            failed = sorted(nid for nid, v in views.items() if _failed_state(v))
            if failed:
                waiting_tids = [str(info.get("thread")) for info in (rec.get("nodes") or {}).values()
                                if startwhen.waiting(threads.get(str(info.get("thread") or "")))]   # blocked too
                rec["cancelled"] = {"at": store.now(), "because": failed, "threads": waiting_tids}
                cancels[did] = (", ".join(failed), waiting_tids)
    done: dict[str, Any] = {"rolled_back": {}, "strays": [], "cancelled": {}}
    for did, entry in orphans:
        if _retire_one(be, did, entry, now_s):
            done.setdefault("retired_remote", []).append(f"{entry.get('board')}/{entry.get('thread')}")
        with store.lock:                           # written back by identity: the record may have been pruned
            owner = _dags().get(did) or {}
            for kept in owner.get("orphaned_remote") or []:
                if kept.get("board") == entry.get("board") and kept.get("thread") == entry.get("thread"):
                    kept.update(entry)
    for did, tids in interrupted.items():
        gone = be.rollback(tids, f"DAG {did} was rolled back: its dispatch was cut off (a restart or a crash)")
        with store.lock:
            cut = _dags().get(did)
            if cut is not None and cut.get("pending"):
                made = [str(i.get("thread") or "") for i in (cut.get("nodes") or {}).values()]
                cut.update({"pending": False, "rolled_back": True, "failed_s": now_s, "rolled_back_threads": gone,
                            "error": f"the dispatch was cut off after {len(made)} node(s) (a restart or a crash): "
                                     f"rolled back {len(gone)} thread(s)"})
        done["rolled_back"][did] = gone
    if strays:
        done["strays"] = be.rollback(strays, "its DAG dispatch is gone: a held node never runs on its own")
    for did, (why, tids) in cancels.items():
        done["cancelled"][did] = [tid for tid in tids
                                  if startwhen.discard(tid, "rule", f"DAG {did} was cancelled: {why} failed")]
    if orphans:
        store.save_and_push()
    if done["rolled_back"] or done["strays"] or done["cancelled"] or done.get("retired_remote"):
        store.log_decision({"thread": "ORCH", "decision": "dag-reconciled", "source": "rule",
                            "message": textrules.short(json.dumps(done, sort_keys=True), 240)})
        store.save_and_push()
    return done


def reconcile_watch(now_s: float | None = None) -> list[str]:
    """The board loop's hook (orch.WATCHES): reconcile, quietly when there is nothing to do."""
    if not isinstance(store.state.get("dags"), dict) or not (store.state.get("dags") or {}):
        return []
    out = reconcile(now_s)
    return [*out["strays"], *[t for v in out["rolled_back"].values() for t in v],
            *[t for v in out["cancelled"].values() for t in v]]


def _thread_state(t: dict[str, Any] | None) -> str:
    if t is None:
        return "gone"
    sw = startwhen.waiting(t)
    if sw is not None:
        return "blocked" if sw.get("blocked") else "waiting"
    if t.get("discarded"):
        return "discarded"
    if t.get("status") == "done":
        return "done"
    if t.get("complete") or t.get("claimsDone"):
        return "goal_reached"
    if t.get("run") == "running" or t.get("status") == "working":
        return "working"
    if t.get("status") == "need":
        return "blocked"
    return str(t.get("status") or "unknown")


def _remote_rows() -> dict[tuple[str, str], dict[str, Any]]:
    try:
        from . import federation
        view = federation.fleet_view()
    except Exception:
        return {}
    return {(str(r.get("board") or ""), str(r.get("thread") or "")): r for r in view.get("threads") or []}


def dag_status(dag_id: str = "") -> dict[str, Any]:
    """Live progress of one DAG (dag_id) or of every DAG kept: each node's thread state (waiting, working,
    goal_reached, done, blocked, remote, ...) and per-wave completion counts. KeyError for an unknown dag_id."""
    with store.lock:
        box = _dags()
        if dag_id and dag_id not in box:
            raise KeyError(f"no DAG {dag_id}")
        records = [box[dag_id]] if dag_id else sorted(box.values(), key=lambda r: str(r.get("created_at") or ""),
                                                      reverse=True)
        snap = [(dict(r), {nid: (dict(info), dict(store.state["threads"].get(info.get("thread") or "") or {})
                                 if info.get("target") == LOCAL and info.get("thread") in store.state["threads"]
                                 else None)
                           for nid, info in (r.get("nodes") or {}).items()}) for r in records]
    rows = _remote_rows() if any(info.get("target") != LOCAL for _, nodes in snap for info, _ in nodes.values()) else {}
    marker = fence.new_marker()
    out = []
    for rec, nodes in snap:
        views = {}
        for nid, (info, t) in nodes.items():
            if info.get("target") == LOCAL:
                state = _thread_state(t)
                sw = startwhen.waiting(t)
                if state == "blocked" and sw is not None and sw.get("blocked") and not sw.get("stall"):
                    state = "failed"                  # it can no longer start by itself: upstream failed
            else:
                row = rows.get((str(info.get("target")), str(info.get("thread"))))
                state = fence.clean(str(row.get("status") or "remote"), marker)[:40] if row else "remote"
            views[nid] = {"thread": info.get("thread", ""), "wave": info.get("wave", 0), "target": info.get("target"),
                          "model": info.get("model", ""), "state": state}
        waves = []
        for w, chunk in enumerate(rec.get("waves") or []):
            states = [views[nid]["state"] for nid in chunk if nid in views]
            finished = sum(1 for s in states if s in ("goal_reached", "done"))
            failed = sum(1 for s in states if _failed_state(s))
            waves.append({"wave": w, "total": len(states), "finished": finished, "failed": failed,
                          "working": sum(1 for s in states if s == "working"),
                          "waiting": sum(1 for s in states if s == "waiting"),
                          "blocked": sum(1 for s in states if s == "blocked"),
                          "complete": bool(states) and finished == len(states)})
        finished_all = sum(w["finished"] for w in waves)
        failed_all = sum(w["failed"] for w in waves)
        settled = all(v["state"] in ("goal_reached", "done") or _failed_state(v["state"]) for v in views.values())
        if rec.get("pending"):
            outcome = "dispatching"
        elif rec.get("rolled_back"):
            outcome = "rolled_back"
        elif rec.get("cancelled"):
            outcome = "cancelled"
        elif views and finished_all == len(views):
            outcome = "succeeded"
        elif failed_all:
            outcome = "failed" if settled else "degraded"   # degraded: some failed, independent branches go on
        else:
            outcome = "running"
        out.append({"dag_id": rec["dag_id"], "topic": rec.get("topic", ""), "created_at": rec.get("created_at"),
                    "batch_id": rec.get("batch_id", ""), "strategy": rec.get("strategy", "none"),
                    "on_failure": rec.get("on_failure", "block"), "outcome": outcome,
                    "orchestrators": rec.get("orchestrators") or [], "total_nodes": len(views),
                    "finished_nodes": finished_all, "failed_nodes": failed_all,
                    "complete": bool(views) and finished_all == len(views),
                    "current_wave": next((w["wave"] for w in waves if not w["complete"]), None),
                    "waves": waves, "nodes": views, **({"error": rec["error"]} if rec.get("error") else {}),
                    **({"warnings": rec["warnings"]} if rec.get("warnings") else {}),
                    **({"cancelled": rec["cancelled"]} if rec.get("cancelled") else {}),
                    **({"orphaned_remote": [dict(e) for e in rec["orphaned_remote"]]}
                       if rec.get("orphaned_remote") else {})})
    return out[0] if dag_id else {"dags": out}

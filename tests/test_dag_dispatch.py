"""DAG dispatch (board/dag_dispatch.py): planning waves, model routing, federated placement, and a live board that
starts each wave by itself through start_when once the wave before it reaches its goal.

Run:  uv run pytest -q tests/test_dag_dispatch.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

TMP = Path(tempfile.mkdtemp(prefix="board-dag-dispatch-"))
os.environ["BOARD_DATA"] = str(TMP)
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, dag_dispatch, federation, store, web
from board.dag_dispatch import DagError, route_node_model, validate_and_plan
from board.db import SqliteBoardStore
from board.federation_crypto import generate_keypair
from board.federation_transport import ChangesPage, PeerTarget, TransportResult, _outbox_command_body

assert config.DATA == TMP, "tests must never touch the real data folder"

sys.path.insert(0, str(Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)


def _node(nid: str, deps: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    return {"id": nid, "title": f"task {nid}", "first_message": f"Do task {nid}.", "depends_on": deps or [], **extra}


def fifteen_nodes() -> dict[str, Any]:
    """Waves of 5 / 4 / 3 / 3."""
    w0 = [_node(f"a{i}") for i in range(5)]
    w1 = [_node(f"b{i}", [f"a{i}", f"a{(i + 1) % 5}"]) for i in range(4)]
    w2 = [_node(f"c{i}", [f"b{i}"]) for i in range(3)]
    w3 = [_node(f"d{i}", [f"c{i}", "a4"]) for i in range(3)]
    return {"topic": "fifteen node refactor", "nodes": [*w0, *w1, *w2, *w3]}


class Planning(unittest.TestCase):
    def test_fifteen_nodes_plan_into_four_waves_of_5_4_3_3(self):
        plan = validate_and_plan(fifteen_nodes())
        self.assertEqual([len(w) for w in plan["waves"]], [5, 4, 3, 3])
        self.assertEqual(plan["waves"][0], ["a0", "a1", "a2", "a3", "a4"])
        by_id = {n["id"]: n for n in plan["nodes"]}
        self.assertEqual(by_id["d1"]["wave"], 3)
        self.assertEqual(by_id["d1"]["waits_on"], ["c1", "a4"])
        self.assertTrue(all(n["target"] == "local" for n in plan["nodes"]))
        self.assertEqual(plan["routing_summary"], {"sonnet": 15})

    def test_max_wave_width_splits_wide_waves_into_sequential_sub_waves(self):
        plan = validate_and_plan({**fifteen_nodes(), "max_wave_width": 2})
        self.assertEqual([len(w) for w in plan["waves"]], [2, 2, 1, 2, 2, 2, 1, 2, 1])
        self.assertTrue(all(len(w) <= 2 for w in plan["waves"]))
        by_id = {n["id"]: n for n in plan["nodes"]}
        self.assertEqual(by_id["a2"]["waits_on"], ["a0", "a1"])      # a continuation chunk waits on the chunk before
        self.assertEqual(by_id["a4"]["waits_on"], ["a2", "a3"])
        self.assertEqual(by_id["b0"]["waits_on"], ["a0", "a1"])      # a level's first chunk waits only on its own deps
        for n in plan["nodes"]:
            for d in n["waits_on"]:
                self.assertLess(by_id[d]["wave"], n["wave"], n["id"])

    def test_a_cycle_is_refused_with_400_naming_its_nodes(self):
        spec = {"topic": "loop", "nodes": [_node("x", ["z"]), _node("y", ["x"]), _node("z", ["y"]), _node("free")]}
        with self.assertRaises(DagError) as ctx:
            validate_and_plan(spec)
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("cycle", str(ctx.exception))
        for nid in ("x", "y", "z"):
            self.assertIn(nid, str(ctx.exception))
        self.assertNotIn("free", str(ctx.exception))
        code, out = _post("/api/dag/plan", spec)
        self.assertEqual(code, 400, out)
        self.assertIn("cycle", out["error"])

    def test_an_unknown_dependency_duplicate_id_or_too_many_nodes_is_refused(self):
        code, out = _post("/api/dag/plan", {"topic": "bad", "nodes": [_node("a", ["ghost"])]})
        self.assertEqual(code, 400, out)
        self.assertIn("ghost", out["error"])
        with self.assertRaises(DagError):
            validate_and_plan({"topic": "dupe", "nodes": [_node("a"), _node("a")]})
        too_many = [_node(f"n{i}") for i in range(dag_dispatch.MAX_DAG_NODES + 1)]
        code, out = _post("/api/dag/plan", {"topic": "big", "nodes": too_many})
        self.assertEqual(code, 400, out)
        self.assertIn(str(dag_dispatch.MAX_DAG_NODES), out["error"])

    def test_model_routing_by_size_and_explicit_override(self):
        self.assertEqual(route_node_model({"size": "tiny"}), "haiku")
        self.assertEqual(route_node_model({"size": "medium", "complexity": "trivial"}), "haiku")
        self.assertEqual(route_node_model({"size": "small"}), "sonnet")
        self.assertEqual(route_node_model({"size": "medium"}), "sonnet")
        self.assertEqual(route_node_model({"size": "large"}), "opus")
        self.assertEqual(route_node_model({"size": "hierarchical"}), "opus")
        self.assertEqual(route_node_model({"size": "tiny", "model": "opus"}), "opus")
        self.assertEqual(route_node_model({"size": "tiny", "engine": "codex"}), "")
        self.assertEqual(route_node_model({"size": "tiny", "engine": "codex", "model": "gpt-x"}), "gpt-x")
        self.assertEqual(route_node_model({"size": "tiny"}, prefer_fast_models=False), "")
        code, out = _post("/api/dag/plan", {"topic": "routing", "nodes": [
            _node("t", size="tiny"), _node("s", size="small"), _node("l", size="large"),
            _node("o", size="tiny", model="opus")]})
        self.assertEqual(code, 200, out)
        self.assertTrue(out["dry_run"])
        self.assertEqual({n["id"]: n["model"] for n in out["nodes"]}, {"t": "haiku", "s": "sonnet", "l": "opus", "o": "opus"})
        self.assertEqual(out["routing_summary"], {"haiku": 1, "sonnet": 1, "opus": 2})
        with store.lock:
            self.assertEqual(store.state.get("dags") or {}, {})          # a plan makes nothing


class RecordingBackend:
    """A plug-in backend: records what the planner asks it to do, and can wait across boards."""

    supports_cross_board_waits = True

    def __init__(self) -> None:
        self.local: list[tuple[str, list[dict[str, Any]]]] = []
        self.remote: list[tuple[str, str]] = []
        self.batches: list[list[str]] = []
        self.orchs: list[list[str]] = []

    def create_local_thread(self, node, *, dag_id, start_when, actor):
        self.local.append((node["id"], start_when))
        return f"L{len(self.local)}"

    def assign_batch(self, tids, *, topic, plan):
        self.batches.append(list(tids))
        return "b-rec"

    def spawn_orchestrator(self, tids, *, summary, batch_id, actor):
        self.orchs.append(list(tids))
        return {"orch_id": f"o{len(self.orchs)}", "scope_thread_ids": tids}

    def place_remote_thread(self, node, *, dag_id, actor):
        self.remote.append((node["id"], node["target"]))
        return {"thread": f"R-{node['id']}", "board": node["target"], "delivered": True}


class FakePeerTransport:
    """A peer board that acks every command: the master's real outbox, mirror and SQLite run against it."""

    def __init__(self) -> None:
        self.delivered: list[tuple[str, str, str]] = []

    def deliver(self, target: PeerTarget, item: dict[str, Any]) -> TransportResult:
        cmd = _outbox_command_body(item)
        self.delivered.append((target.board_id, str(cmd.get("thread_id")), str(cmd.get("op"))))
        return TransportResult("acked", 200, {})

    def pull_changes(self, target: PeerTarget, after_seq: int, limit: int = 200) -> ChangesPage:
        return ChangesPage(target.board_id, [], after_seq)

    def fetch_thread_messages(self, target, thread_id, limit=100, before=None):
        return {"messages": []}

    def fetch_quota_digest(self, target: PeerTarget) -> dict[str, Any] | None:
        return None


class FederatedPlacement(unittest.TestCase):
    def setUp(self):
        with store.lock:
            store.state["dags"] = {}

    def test_custom_backend_round_robins_peers_and_keeps_cross_board_waits(self):
        be = RecordingBackend()
        spec = {"topic": "fleet fan out", "federated_boards": ["peer-a", "peer-b"], "orchestrator_strategy": "per_group",
                "nodes": [_node("r1"), _node("r2"), _node("r3", ["r1"]),
                          _node("l1", target_board="local", orch_group="g"),
                          _node("l2", ["l1", "r2"], target_board="local", orch_group="g")]}
        out = dag_dispatch.dispatch_dag(spec, backend=be, actor="orchestrator")
        self.assertTrue(out["ok"])
        self.assertEqual(be.remote, [("r1", "peer-a"), ("r2", "peer-b"), ("r3", "peer-a")])
        self.assertEqual(be.local[0], ("l1", []))
        self.assertEqual(be.local[1], ("l2", [{"thread": "L1", "is": "goal_reached"}, {"thread": "R-r2", "is": "goal_reached"}]))
        self.assertEqual(be.batches, [["L1", "L2"]])
        self.assertEqual(be.orchs, [["L1", "L2"]])
        self.assertEqual(out["node_to_thread"]["r3"], "R-r3")
        self.assertEqual([p["board"] for p in out["remote_placements"]], ["peer-a", "peer-b", "peer-a"])
        status = dag_dispatch.dag_status(out["dag_id"])
        self.assertEqual(status["nodes"]["r1"]["state"], "remote")
        self.assertEqual(status["total_nodes"], 5)

    def _runtime(self, tmp: Path, transport: FakePeerTransport) -> federation.FederationRuntime:
        kid, priv, _ = generate_keypair(issuer="master")
        peers = {name: {"carrier": "direct", "url": f"http://127.0.0.1:9/{name}", "key_id": kid, "private_key_b64": priv,
                        "require_signed_receipts": False}
                 for name in ("peer-a", "peer-b")}
        cfg = federation.load_config({"enabled": True, "role": "master", "board_id": "master", "peers": peers,
                                      "quota_digest": {"enabled": True}}, allow_inline_secrets=True)
        return federation.FederationRuntime(cfg, SqliteBoardStore(tmp / "master.db"), transport=transport,
                                            reconcile_live_state=False)

    def test_board_backend_places_nodes_through_a_real_federation_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakePeerTransport()
            rt = self._runtime(Path(tmp), transport)
            federation._active_runtime = rt
            try:
                out = dag_dispatch.dispatch_dag({"topic": "remote only", "federated_boards": ["peer-a", "peer-b"],
                                                 "nodes": [_node("x"), _node("y"), _node("z")]}, actor="orchestrator")
                self.assertEqual([p["board"] for p in out["remote_placements"]], ["peer-a", "peer-b", "peer-a"])
                self.assertTrue(all(p["delivered"] for p in out["remote_placements"]))
                ops = [(b, op) for b, _, op in transport.delivered]
                self.assertEqual(ops.count(("peer-a", "thread.create")), 2)
                self.assertEqual(ops.count(("peer-b", "thread.send")), 1)
                self.assertEqual(out["threads"], [])                 # nothing local, so no local batch either
                with store.lock:
                    rec = store.state["dags"][out["dag_id"]]
                self.assertEqual(rec["nodes"]["y"]["target"], "peer-b")
                self.assertTrue(rec["nodes"]["y"]["thread"].startswith("master-"))

                # "auto": the federation's quota-rebalanced pick (no digest yet: every peer is green, first by name)
                auto = dag_dispatch.dispatch_dag({"topic": "auto placed", "federated_boards": "auto",
                                                  "nodes": [_node("q")]}, actor="orchestrator", dry_run=True)
                self.assertEqual(auto["nodes"][0]["target"], "peer-a")

                # a dependency across boards is refused, not silently dropped
                code, res = _post("/api/dag/dispatch", {"topic": "cross board", "federated_boards": ["peer-a"],
                                                        "nodes": [_node("up"), _node("down", ["up"])]})
                self.assertEqual(code, 400, res)
                self.assertIn("only wait on threads of this board", res["error"])
            finally:
                federation._active_runtime = None
        # federation off: "auto" stays on this board
        plan = dag_dispatch.dispatch_dag({"topic": "auto off", "federated_boards": "auto", "nodes": [_node("q")]},
                                         dry_run=True)
        self.assertEqual(plan["nodes"][0]["target"], "local")


class ExperimentAdapterPayloads(unittest.TestCase):
    """board/experiments/adapters.py builds /api/dag/dispatch payloads and reads the reply: both ends line up."""

    def _spec(self):
        from board.experiments.spec import spec_from_dict
        return spec_from_dict({
            "id": "E-401", "title": "DAG payload round trip", "hypothesis": "the board takes the adapter's payload",
            "design": "bundle", "bundle_factors": ["model", "effort"],
            "arms": {"small": {"engine": "fixture-agent", "model": "fixture-small/turns:1", "effort": "low", "size": "small"},
                     "big": {"engine": "fixture-agent", "model": "fixture-large/turns:1", "effort": "high", "size": "small"}},
            "workload": {"task_count": 3, "repeats": 1}, "primary": "pass rate", "rule": "confirm if big wins",
            "budget": {"usd": 0.0, "window_share": 0.0, "gh_calls": 0, "boards": 2, "hours": 1.0}, "case_study": True})

    def test_adapter_payload_dispatches_and_its_reply_reader_finds_every_thread(self):
        from board.experiments.adapters import HttpDagAdapter, build_dag_payload
        spec = self._spec()
        tasks = [{"id": "t1", "prompt": "one"}, {"id": "t2", "prompt": "two"},
                 {"id": "t3", "prompt": "three", "depends_on": ["t1"]}]
        payload = build_dag_payload(spec, "big", spec.arms["big"], tasks)
        be = RecordingBackend()
        reply = dag_dispatch.dispatch_dag(payload, backend=be, actor="orchestrator")
        self.assertEqual(reply["topic"], "E-401 big")                      # topic defaults from experiment and arm
        self.assertEqual([w["nodes"] for w in reply["waves"]], [["big:t1", "big:t2"], ["big:t3"]])
        self.assertEqual(be.local[2], ("big:t3", [{"thread": "L1", "is": "goal_reached"}]))
        self.assertEqual({n["id"]: n["thread"] for n in reply["nodes"]}, reply["node_to_thread"])
        self.assertEqual([n["task_id"] for n in reply["nodes"]], ["t1", "t2", "t3"])
        nodes = HttpDagAdapter("", name="board-1")._nodes_from_dag_reply(payload, reply)
        self.assertEqual({k: v["thread"] for k, v in nodes.items()}, {"big:t1": "L1", "big:t2": "L2", "big:t3": "L3"})
        self.assertEqual({v["board"] for v in nodes.values()}, {"board-1"})

    def test_top_level_target_board_is_every_nodes_default_board(self):
        from board.experiments.adapters import build_dag_payload
        spec = self._spec()
        payload = build_dag_payload(spec, "small", spec.arms["small"], [{"id": "a", "prompt": "x"}, {"id": "b", "prompt": "y"}],
                                    target_board="board-2")
        be = RecordingBackend()
        reply = dag_dispatch.dispatch_dag(payload, backend=be, actor="orchestrator")
        self.assertEqual(be.remote, [("small:a", "board-2"), ("small:b", "board-2")])
        self.assertEqual({n["board"] for n in reply["nodes"]}, {"board-2"})
        self.assertEqual([n["thread"] for n in reply["nodes"]], ["R-small:a", "R-small:b"])
        with self.assertRaises(DagError):                                   # where is cloud or local only
            validate_and_plan({"topic": "w", "nodes": [_node("a", where="moon")]})


class Guards(unittest.TestCase):
    def setUp(self):
        with store.lock:
            store.state["dags"] = {}

    def test_a_node_in_the_board_checkout_is_refused_before_any_thread_and_frees_its_id(self):
        with store.lock:
            before = set(store.state["threads"])
        spec = {"topic": "guarded", "dag_id": "dag-guard",
                "nodes": [_node("first", cloud=False, cwd=str(ROOT)), _node("bad", ["first"], cloud=False, cwd=str(TMP))]}
        code, out = _post("/api/dag/dispatch", spec)
        self.assertEqual(code, 400, out)
        self.assertIn("running Board checkout", out["error"])
        with store.lock:
            self.assertEqual(set(store.state["threads"]), before)         # preflight: nothing was made
            self.assertNotIn("dag-guard", store.state["dags"])           # and the id is free again

    def test_a_dag_id_in_use_is_refused_with_409(self):
        be = RecordingBackend()
        dag_dispatch.dispatch_dag({"topic": "first", "dag_id": "dag-twice", "nodes": [_node("a")]}, backend=be)
        with self.assertRaises(DagError) as ctx:
            dag_dispatch.dispatch_dag({"topic": "second", "dag_id": "dag-twice", "nodes": [_node("a")]}, backend=be)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(len(be.local), 1)


class Routes(unittest.TestCase):
    def test_dag_routes_are_open_to_agents_and_the_relay_in_both_lists(self):
        from board import policy
        for path in ("/api/dag/plan", "/api/dag/dispatch"):
            self.assertIn(path, web.AGENT_PATHS)
            self.assertIn(path, web.RELAY_ACTIONS)
        self.assertIn("/api/dag/status", web.AGENT_READS)
        old = os.environ.get("BOARD_PORT")
        self.addCleanup(lambda: os.environ.pop("BOARD_PORT") if old is None else os.environ.update(BOARD_PORT=old))
        os.environ["BOARD_PORT"] = str(config.PORT)
        url = f"http://127.0.0.1:{config.PORT}"

        def call(path: str) -> str:
            return f'curl -s -X POST {url}{path} -H "Origin: {url}" -H "X-Board-Token: abc" --data-binary @d.json'
        for path in ("/api/dag/plan", "/api/dag/dispatch", "/api/dag/status"):
            self.assertEqual(policy.board_own(call(path)), [], path)
        self.assertTrue(policy.board_own(call("/api/dag/other")))           # only those three shapes are open

    def test_a_dag_without_nodes_is_refused(self):
        code, out = _post("/api/dag/dispatch", {"topic": "x"})
        self.assertEqual(code, 400, out)
        self.assertIn("nodes", out["error"])


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class LiveBoardDag(unittest.TestCase):
    """A real server.py with its own BOARD_DATA and the fixture agent: waves start by themselves."""

    def _req(self, path: str, body: dict[str, Any] | None = None, *, cookie: bool = True) -> tuple[int, dict[str, Any]]:
        headers = {"Host": f"127.0.0.1:{self.port}"}
        if cookie:
            headers["Cookie"] = self.cookie
        raw = None
        if body is not None:
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body).encode("utf-8")
        conn = HTTPConnection("127.0.0.1", self.port, timeout=25)
        try:
            conn.request("GET" if body is None else "POST", path, raw, headers)
            with conn.getresponse() as resp:
                data = resp.read()
                return resp.status, (json.loads(data) if data else {})
        finally:
            conn.close()

    def _wait(self, what: str, check, timeout: float = 90.0) -> Any:
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = check()
            if last:
                return last
            time.sleep(0.3)
        _, st = self._req("/api/state")
        self.fail(f"timed out waiting for {what}: {json.dumps(st.get('threads'), default=str)[:3000]}")

    def test_three_wave_dag_starts_each_wave_when_the_one_before_reaches_its_goal(self):
        with tempfile.TemporaryDirectory(prefix="dag-live-", ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            data_dir, work_dir = root / "data", root / "work"
            data_dir.mkdir()
            work_dir.mkdir()
            self.port = _free_port()
            settings = data_dir / "board-settings.json"
            settings.write_text(json.dumps({
                "agents": "fixture-agent", "default_where": "local", "local_runs_max": 6,
                "self_update": {"mode": "off"}, "review_gate": False, "settle_routine": False,
                "fixture_agent": {"enabled": True, "decider_mode": "stub", "decision": "auto"},
            }), encoding="utf-8")
            authority = data_dir / "authority.md"
            authority.write_text((ROOT / "authority.example.md").read_text(encoding="utf-8"), encoding="utf-8")
            env = dict(os.environ)
            env.update({"BOARD_DATA": str(data_dir), "BOARD_PORT": str(self.port), "BOARD_SETTINGS": str(settings),
                        "BOARD_AUTHORITY": str(authority), "BOARD_POLICY": "strict", "BOARD_SELF_UPDATE": "0",
                        "BOARD_CANARY": "0", "BOARD_NO_BROWSER": "1", "BOARD_FIXTURE_AGENT": "1",
                        "BOARD_FIXTURE_DECIDER_MODE": "stub"})
            env.pop("BOARD_SESSION", None)
            env.pop("BOARD_SESSION_FILE", None)
            proc = subprocess.Popen([sys.executable, "-I", str(ROOT / "server.py")], cwd=str(ROOT), env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                self.cookie = ""
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline and not self.cookie:
                    try:
                        conn = HTTPConnection("127.0.0.1", self.port, timeout=2)
                        conn.request("GET", "/login", headers={"Host": f"127.0.0.1:{self.port}"})
                        with conn.getresponse() as r:
                            r.read()
                            if r.status in (200, 303) and r.getheader("Set-Cookie"):
                                self.cookie = str(r.getheader("Set-Cookie")).split(";", 1)[0]
                        conn.close()
                    except OSError:
                        time.sleep(0.1)
                self.assertTrue(self.cookie, "live server did not start")

                common = {"engine": "fixture-agent", "cloud": False, "cwd": str(work_dir)}
                slow = {**common, "model": "fixture-small/chaos:slow_chunks:400"}
                spec = {"topic": "live dag", "dag_id": "dag-live", "orchestrator_strategy": "per_wave", "nodes": [
                    {"id": "a", "title": "wave one a", "first_message": "First part.", "size": "tiny", **slow},
                    {"id": "b", "title": "wave one b", "first_message": "Second part.", "size": "tiny", **slow},
                    {"id": "c", "title": "wave two", "first_message": "Join both.", "depends_on": ["a", "b"], **common},
                    {"id": "d", "title": "wave three", "first_message": "Finish.", "depends_on": ["c"], **common},
                ]}
                code, plan = self._req("/api/dag/plan", spec)
                self.assertEqual(code, 200, plan)
                self.assertEqual([w["nodes"] for w in plan["waves"]], [["a", "b"], ["c"], ["d"]])
                code, out = self._req("/api/dag/dispatch", spec)
                self.assertEqual(code, 200, out)
                tids = out["node_to_thread"]
                self.assertEqual(out["total_nodes"], 4)
                self.assertTrue(out["batch_id"])
                self.assertEqual(len(out["orchestrators"]), 3)

                _, st = self._req("/api/state")
                ths = st["threads"]
                for nid in ("a", "b"):
                    self.assertNotIn("startWhen", ths[tids[nid]])     # wave 0 runs at once
                self.assertEqual({c["thread"] for c in ths[tids["c"]]["startWhen"]["conds"]}, {tids["a"], tids["b"]})
                self.assertTrue(all(c["is"] == "goal_reached" for c in ths[tids["c"]]["startWhen"]["conds"]))
                self.assertEqual([c["thread"] for c in ths[tids["d"]]["startWhen"]["conds"]], [tids["c"]])
                self.assertEqual({ths[t]["batch"] for t in tids.values()}, {out["batch_id"]})

                code, orchs = self._req("/api/orchestrators")
                self.assertEqual(code, 200)
                scoped = {o["orch_id"]: o["scope_thread_ids"] for o in orchs["orchestrators"] if o["role"] == "batch"}
                self.assertEqual(sorted(map(sorted, scoped.values())),
                                 sorted([sorted([tids["a"], tids["b"]]), [tids["c"]], [tids["d"]]]))

                code, status = self._req("/api/dag/status?dag_id=dag-live", cookie=False)   # open read for agents
                self.assertEqual(code, 200, status)
                self.assertEqual(status["nodes"]["c"]["state"], "waiting")
                self.assertEqual(status["nodes"]["d"]["state"], "waiting")
                self.assertEqual(self._req("/api/dag/status?dag_id=nope")[0], 404)

                def started(nid: str):
                    _, s = self._req("/api/state")
                    t = s["threads"][tids[nid]]
                    return s if "startWhen" not in t else None

                # wave 0 reaches its goal -> the board's own startwhen.due starts wave 1, then wave 2
                self._wait("wave 1 to start", lambda: started("c"))
                code, status = self._req("/api/dag/status?dag_id=dag-live")
                self.assertTrue(status["waves"][0]["complete"], status)
                self._wait("wave 2 to start", lambda: started("d"))

                def finished():
                    _, s = self._req("/api/dag/status?dag_id=dag-live")
                    return s if s["complete"] else None

                final = self._wait("the whole DAG to finish", finished)
                self.assertEqual([w["finished"] for w in final["waves"]], [2, 1, 1])
                code, all_dags = self._req("/api/dag/status")
                self.assertEqual([d["dag_id"] for d in all_dags["dags"]], ["dag-live"])
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()

"""DAG dispatch hardening (board/dag_dispatch.py, board/startwhen.py): deterministic chaos and property tests, one
class per failure mode of the earlier GitHub Actions factory that docs/dag-hardening-audit.md catalogs.

The board's own backend makes real threads in an isolated BOARD_DATA. startwhen.START_BURST is 0 by default here,
so a released node never launches an agent; the tests that check starts put a recorder on runs.start_run, the only
seam (a real run would launch an agent CLI).

Run:  uv run pytest -q tests/test_dag_hardening.py
"""
from __future__ import annotations

import os
import random
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

TMP = Path(tempfile.mkdtemp(prefix="board-dag-hardening-"))
os.environ["BOARD_DATA"] = str(TMP)
os.environ["BOARD_FIXTURE_AGENT"] = "1"       # the zero-cost fixture engine: no agent CLI needs to be installed
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, dag_dispatch, federation, startwhen, store, web
from board.dag_dispatch import BoardDispatchBackend, DagError, TransientDispatchError, validate_and_plan
from board.db import SqliteBoardStore
from board.federation_crypto import generate_keypair
from board.federation_transport import ChangesPage, PeerTarget, TransportResult, _outbox_command_body

assert config.DATA == TMP, "tests must never touch the real data folder"

sys.path.insert(0, str(Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)

WORK = Path(tempfile.mkdtemp(prefix="board-dag-work-"))


def _node(nid: str, deps: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    return {"id": nid, "title": f"task {nid}", "first_message": f"Do task {nid}.", "depends_on": deps or [], **extra}


def _spec(dag_id: str, nodes: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"topic": f"hardening {dag_id}", "dag_id": dag_id,
            "defaults": {"cloud": False, "cwd": str(WORK), "engine": "fixture-agent"},
            "nodes": nodes, **extra}


def _dag_threads(dag_id: str) -> dict[str, dict[str, Any]]:
    with store.lock:
        return {tid: dict(t) for tid, t in store.state["threads"].items()
                if isinstance(t.get("dag"), dict) and t["dag"].get("id") == dag_id}


def _queued(tid: str) -> list[dict[str, Any]]:
    with store.lock:
        return [m for m in store.state["messages"] if m["thread"] == tid and m.get("state") in ("queued", "running")]


class _Env(unittest.TestCase):
    def setUp(self):
        self._saved = (startwhen.START_BURST, dag_dispatch._sleep, dag_dispatch.IDEMPOTENCY_WINDOW_S,
                       startwhen.runs.start_run)
        startwhen.START_BURST = 0
        self.sleeps: list[float] = []
        dag_dispatch._sleep = self.sleeps.append
        self.runs: list[str] = []
        self.runs_lock = threading.Lock()

        def record_run(tid: str, msg: dict[str, Any]) -> None:
            with self.runs_lock:
                self.runs.append(tid)
        startwhen.runs.start_run = record_run
        with store.lock:
            store.state["dags"] = {}
            leftovers = [tid for tid, t in store.state["threads"].items() if startwhen.waiting(t)]
            for tid in leftovers:                                               # another test's waiting nodes
                store.state["threads"][tid].pop("dagHold", None)
        for tid in leftovers:
            startwhen.discard(tid, "user")

    def tearDown(self):
        (startwhen.START_BURST, dag_dispatch._sleep, dag_dispatch.IDEMPOTENCY_WINDOW_S,
         startwhen.runs.start_run) = self._saved


class FlakyBackend(BoardDispatchBackend):
    """The board's own backend with injected faults: fail[node] is a list of exceptions raised by successive tries
    (None: that try succeeds); lost[node]: the thread is made, then the reply is lost (an OSError)."""

    def __init__(self, fail: dict[str, list[BaseException | None]] | None = None, lost: set[str] | None = None,
                 batch_error: BaseException | None = None, orch_error: BaseException | None = None,
                 during: Any = None) -> None:
        self.fail = {k: list(v) for k, v in (fail or {}).items()}
        self.lost = set(lost or ())
        self.batch_error = batch_error
        self.orch_error = orch_error
        self.during = during
        self.tries: dict[str, int] = {}

    def create_local_thread(self, node, *, dag_id, start_when, actor):
        nid = node["id"]
        self.tries[nid] = self.tries.get(nid, 0) + 1
        if self.during is not None:
            self.during(nid)
        queue = self.fail.get(nid) or []
        if queue:
            exc = queue.pop(0)
            if exc is not None:
                raise exc
        tid = super().create_local_thread(node, dag_id=dag_id, start_when=start_when, actor=actor)
        if nid in self.lost:
            self.lost.discard(nid)
            raise OSError("connection reset after the thread was made")
        return tid

    def assign_batch(self, tids, *, topic, plan):
        if self.batch_error is not None:
            raise self.batch_error
        return super().assign_batch(tids, topic=topic, plan=plan)

    def spawn_orchestrator(self, tids, *, summary, batch_id, actor):
        if self.orch_error is not None:
            raise self.orch_error
        return {"orch_id": f"o-{len(tids)}", "scope_thread_ids": tids}


# ---- cycle / diamond / wave edge bugs ------------------------------------------------------------------------------

def _random_dag(rng: random.Random, n: int, p: float) -> list[dict[str, Any]]:
    """A random DAG in topological order (edges only point back), shuffled so the planner must sort it."""
    nodes = [_node(f"n{i}", [f"n{j}" for j in range(i) if rng.random() < p]) for i in range(n)]
    rng.shuffle(nodes)
    return nodes


def _depth(nodes: list[dict[str, Any]]) -> dict[str, int]:
    by = {x["id"]: x for x in nodes}
    memo: dict[str, int] = {}

    def d(nid: str) -> int:
        if nid not in memo:
            memo[nid] = 1 + max((d(p) for p in by[nid]["depends_on"]), default=-1)
        return memo[nid]
    return {nid: d(nid) for nid in by}


class WavePlanningProperties(unittest.TestCase):
    def test_random_dags_plan_into_waves_that_respect_every_edge(self):
        rng = random.Random(20270101)  # noqa: S311 - seeded for reproducible property tests
        for case in range(300):
            nodes = _random_dag(rng, rng.randint(1, 30), rng.choice([0.0, 0.05, 0.15, 0.4]))
            if any(len(x["depends_on"]) > startwhen.MAX_CONDS for x in nodes):
                continue
            plan = validate_and_plan({"topic": "prop", "nodes": nodes})
            wave = {x["id"]: x["wave"] for x in plan["nodes"]}
            self.assertEqual(sorted(wave), sorted(x["id"] for x in nodes), case)        # each node exactly once
            self.assertEqual(sum(len(w) for w in plan["waves"]), len(nodes), case)
            for x in nodes:
                for d in x["depends_on"]:
                    self.assertLess(wave[d], wave[x["id"]], (case, x["id"], d))   # a dependency is in a wave before
            self.assertEqual(wave, _depth(nodes), case)                         # no cap: the wave is the longest path

    def test_a_wave_width_cap_never_lets_a_wave_exceed_it_and_gates_each_chunk(self):
        rng = random.Random(7)  # noqa: S311 - seeded for reproducible property tests
        for case in range(150):
            width = rng.randint(1, 5)
            nodes = _random_dag(rng, rng.randint(2, 24), 0.1)
            try:
                plan = validate_and_plan({"topic": "prop", "nodes": nodes, "max_wave_width": width})
            except DagError as exc:
                self.assertIn("waits on at most", str(exc))                    # refused, never silently truncated
                continue
            self.assertTrue(all(len(w) <= width for w in plan["waves"]), case)
            by = {x["id"]: x for x in plan["nodes"]}
            for x in plan["nodes"]:
                for d in x["waits_on"]:
                    self.assertLess(by[d]["wave"], x["wave"], case)

    def test_random_cycles_are_always_refused_naming_only_the_nodes_in_or_behind_the_cycle(self):
        rng = random.Random(11)  # noqa: S311 - seeded for reproducible property tests
        for case in range(200):
            n = rng.randint(2, 20)
            nodes = [_node(f"n{i}", [f"n{i - 1}"] if i else []) for i in range(n)]
            lo, hi = sorted(rng.sample(range(n), 2))
            nodes[lo]["depends_on"].append(f"n{hi}")                            # a back edge closes a cycle lo..hi
            with self.assertRaises(DagError) as ctx:
                validate_and_plan({"topic": "cyc", "nodes": nodes})
            self.assertEqual(ctx.exception.status, 400)
            named = set(str(ctx.exception).split(": ", 1)[1].split(" wait on")[0].split(", "))
            self.assertEqual(named, {f"n{i}" for i in range(lo, n)}, case)      # the cycle and what waits behind it

    def test_a_diamond_join_waits_on_each_parent_once_even_when_named_twice(self):
        plan = validate_and_plan({"topic": "diamond", "nodes": [
            _node("a"), _node("b", ["a"]), _node("c", ["a"]), _node("d", ["b", "c", "b", "c"])]})
        d = next(x for x in plan["nodes"] if x["id"] == "d")
        self.assertEqual(d["waits_on"], ["b", "c"])
        self.assertEqual(plan["waves"], [["a"], ["b", "c"], ["d"]])

    def test_node_ids_with_spaces_plan_and_route_without_crashing(self):
        plan = validate_and_plan({"topic": "spaces", "nodes": [_node(" a "), _node("b", ["a"], model=" opus ")]})
        by = {x["id"]: x for x in plan["nodes"]}
        self.assertEqual(sorted(by), ["a", "b"])
        self.assertTrue(by["a"]["model_routed"])
        self.assertFalse(by["b"]["model_routed"])

    def test_an_unknown_failure_policy_is_refused(self):
        with self.assertRaises(DagError) as ctx:
            validate_and_plan({"topic": "p", "on_failure": "retry_forever", "nodes": [_node("a")]})
        self.assertIn("on_failure", str(ctx.exception))
        self.assertEqual(validate_and_plan({"topic": "p", "nodes": [_node("a")]})["on_failure"], "block")


# ---- partial wave failures / orphaned children: all or nothing -----------------------------------------------------

class AllOrNothingDispatch(_Env):
    def test_a_failure_midway_rolls_back_every_node_already_made(self):
        be = FlakyBackend(fail={"c": [DagError("node c: refused", status=409)]})
        nodes = [_node("a"), _node("b"), _node("c", ["a"]), _node("d", ["c"])]
        with self.assertRaises(DagError) as ctx:
            dag_dispatch.dispatch_dag(_spec("dag-midway", nodes), backend=be)
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("rolled back (2 thread(s) discarded)", str(ctx.exception))
        made = _dag_threads("dag-midway")
        self.assertEqual(len(made), 2)
        for tid, t in made.items():
            self.assertTrue(t["discarded"], tid)
            self.assertNotIn("startWhen", t)
            self.assertNotIn("dagHold", t)
            self.assertEqual(_queued(tid), [])                                  # nothing of it ever runs
        status = dag_dispatch.dag_status("dag-midway")
        self.assertEqual(status["outcome"], "rolled_back")
        self.assertFalse(status["complete"])
        self.assertEqual(sorted(ctx.exception.extra["partial"]["rolled_back"]), sorted(made))

    def test_nodes_stay_held_until_the_commit_so_a_concurrent_loop_round_cannot_start_them(self):
        seen: dict[str, Any] = {}
        startwhen.START_BURST = 10

        def loop_round(nid: str) -> None:
            if nid == "b":                                                      # a is made and its time has passed
                a = next(iter(_dag_threads("dag-held")))
                seen["due"] = [t for t in startwhen.due() if t == a]
                seen["user_start"] = startwhen.start(a, "user pressed start", "user")
                with store.lock:
                    seen["refusal"] = startwhen.refusal(store.state["threads"][a], "rule")
        be = FlakyBackend(during=loop_round)
        out = dag_dispatch.dispatch_dag(_spec("dag-held", [_node("a"), _node("b")]), backend=be)
        self.assertEqual(seen["due"], [])
        self.assertFalse(seen["user_start"])
        self.assertIn("still being dispatched", seen["refusal"])
        self.assertEqual(sorted(t for t in self.runs if t in out["threads"]), sorted(out["threads"]))   # once each
        self.assertTrue(all("dagHold" not in t for t in _dag_threads("dag-held").values()))

    def test_a_batch_failure_after_every_node_is_made_rolls_them_all_back(self):
        be = FlakyBackend(batch_error=DagError("batch refused", status=409))
        with self.assertRaises(DagError):
            dag_dispatch.dispatch_dag(_spec("dag-batch", [_node("a"), _node("b", ["a"])]), backend=be)
        self.assertTrue(all(t["discarded"] for t in _dag_threads("dag-batch").values()))
        self.assertEqual(dag_dispatch.dag_status("dag-batch")["outcome"], "rolled_back")

    def test_an_orchestrator_failure_after_the_commit_is_a_warning_not_a_half_dag(self):
        be = FlakyBackend(orch_error=RuntimeError("scoped orchestrator cap reached"))
        out = dag_dispatch.dispatch_dag(_spec("dag-orch", [_node("a"), _node("b", ["a"])],
                                              orchestrator_strategy="single"), backend=be)
        self.assertTrue(out["ok"])
        self.assertEqual(len(out["warnings"]), 1)
        self.assertIn("scoped orchestrator cap reached", out["warnings"][0])
        self.assertTrue(all(not t.get("discarded") for t in _dag_threads("dag-orch").values()))
        self.assertEqual(dag_dispatch.dag_status("dag-orch")["warnings"], out["warnings"])


# ---- non-idempotent retries / duplicate dispatch / concurrent dispatchers -----------------------------------------

class IdempotentDispatch(_Env):
    def test_the_same_dag_sent_twice_replays_the_first_answer_and_makes_nothing(self):
        spec = _spec("dag-twice", [_node("a"), _node("b", ["a"])])
        first = dag_dispatch.dispatch_dag(spec, backend=FlakyBackend())
        again = dag_dispatch.dispatch_dag(spec, backend=FlakyBackend())
        self.assertTrue(again["replayed"])
        self.assertEqual(again["node_to_thread"], first["node_to_thread"])
        self.assertEqual(len(_dag_threads("dag-twice")), 2)

    def test_a_client_retry_without_a_dag_id_replays_inside_the_window_only(self):
        spec = {"topic": "no id retry", "defaults": {"cloud": False, "cwd": str(WORK), "engine": "fixture-agent"},
                "nodes": [_node("a")]}
        first = dag_dispatch.dispatch_dag(spec, backend=FlakyBackend(), actor="orchestrator")
        again = dag_dispatch.dispatch_dag(spec, backend=FlakyBackend(), actor="orchestrator")
        self.assertEqual(again["dag_id"], first["dag_id"])
        self.assertTrue(again["replayed"])
        other = dag_dispatch.dispatch_dag(spec, backend=FlakyBackend(), actor="user")   # another actor: its own DAG
        self.assertNotEqual(other["dag_id"], first["dag_id"])
        dag_dispatch.IDEMPOTENCY_WINDOW_S = 0.0
        later = dag_dispatch.dispatch_dag(spec, backend=FlakyBackend(), actor="orchestrator")
        self.assertNotEqual(later["dag_id"], first["dag_id"])
        self.assertNotIn("replayed", later)

    def test_a_different_spec_under_a_dag_id_in_use_is_refused_with_409(self):
        dag_dispatch.dispatch_dag(_spec("dag-taken", [_node("a")]), backend=FlakyBackend())
        with self.assertRaises(DagError) as ctx:
            dag_dispatch.dispatch_dag(_spec("dag-taken", [_node("other")]), backend=FlakyBackend())
        self.assertEqual(ctx.exception.status, 409)

    def test_concurrent_dispatches_of_one_dag_make_exactly_one_set_of_threads(self):
        spec = _spec("dag-race", [_node("a"), _node("b", ["a"]), _node("c", ["a"])])
        gate = threading.Barrier(8)
        results: list[Any] = []
        lock = threading.Lock()

        def slow(nid: str) -> None:
            time.sleep(0.02)

        def worker() -> None:
            gate.wait()
            try:
                out: Any = dag_dispatch.dispatch_dag(spec, backend=FlakyBackend(during=slow))
            except DagError as exc:
                out = exc
            with lock:
                results.append(out)
        ts = [threading.Thread(target=worker) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        made = [r for r in results if isinstance(r, dict) and not r.get("replayed")]
        self.assertEqual(len(made), 1, results)
        for r in results:
            if isinstance(r, DagError):
                self.assertEqual(r.status, 409)
                self.assertIn("being dispatched", str(r))
            elif r.get("replayed"):
                self.assertEqual(r["node_to_thread"], made[0]["node_to_thread"])
        self.assertEqual(len(_dag_threads("dag-race")), 3)


# ---- retry storms / rate-limit thundering herds: bounded retries, backoff, start bursts ----------------------------

class BoundedRetries(_Env):
    def test_transient_errors_are_retried_with_growing_capped_backoff(self):
        be = FlakyBackend(fail={"a": [TransientDispatchError("429 rate limited"), OSError("reset"), None]})
        out = dag_dispatch.dispatch_dag(_spec("dag-transient", [_node("a")]), backend=be)
        self.assertTrue(out["ok"])
        self.assertEqual(be.tries["a"], 3)
        self.assertEqual(out["retries"], {"a": 2})
        self.assertEqual(len(self.sleeps), 2)
        self.assertLess(self.sleeps[0], self.sleeps[1] * 1.01 + dag_dispatch.RETRY_BASE_S)
        self.assertTrue(all(0 < s <= dag_dispatch.RETRY_MAX_S for s in self.sleeps))

    def test_a_persistent_transient_error_stops_after_node_attempts_and_rolls_back(self):
        errors: list[BaseException | None] = [OSError("down")] * 10
        be = FlakyBackend(fail={"b": errors})
        with self.assertRaises(DagError) as ctx:
            dag_dispatch.dispatch_dag(_spec("dag-storm", [_node("a"), _node("b")]), backend=be)
        self.assertEqual(be.tries["b"], dag_dispatch.NODE_ATTEMPTS)          # no retry storm
        self.assertEqual(len(self.sleeps), dag_dispatch.NODE_ATTEMPTS - 1)
        self.assertEqual(ctx.exception.status, 500)
        self.assertTrue(all(t["discarded"] for t in _dag_threads("dag-storm").values()))

    def test_a_permanent_error_is_not_retried(self):
        be = FlakyBackend(fail={"a": [DagError("node a: bad folder", status=400)]})
        with self.assertRaises(DagError):
            dag_dispatch.dispatch_dag(_spec("dag-permanent", [_node("a")]), backend=be)
        self.assertEqual(be.tries["a"], 1)
        self.assertEqual(self.sleeps, [])

    def test_a_retry_after_a_lost_reply_reuses_the_thread_instead_of_making_a_second(self):
        be = FlakyBackend(lost={"a"})
        out = dag_dispatch.dispatch_dag(_spec("dag-lost", [_node("a"), _node("b", ["a"])]), backend=be)
        self.assertEqual(be.tries["a"], 1)                                     # found, not made again
        made = _dag_threads("dag-lost")
        self.assertEqual(len(made), 2)
        self.assertEqual(sorted(made), sorted(out["node_to_thread"].values()))
        b = made[out["node_to_thread"]["b"]]
        self.assertEqual([c["thread"] for c in b["startWhen"]["conds"]], [out["node_to_thread"]["a"]])

    def test_backoff_jitter_is_reproducible_capped_and_spreads_nodes(self):
        a = [dag_dispatch.backoff_delay(k, key="dag:a") for k in range(1, 9)]
        self.assertEqual(a, [dag_dispatch.backoff_delay(k, key="dag:a") for k in range(1, 9)])
        self.assertTrue(all(0 < d <= dag_dispatch.RETRY_MAX_S for d in a))
        firsts = {dag_dispatch.backoff_delay(1, key=f"dag:n{i}") for i in range(20)}
        self.assertGreater(len(firsts), 10)                                    # twenty nodes don't retry in lockstep

    def test_a_rolled_back_dag_id_is_resent_only_after_backoff_and_a_bounded_number_of_times(self):
        spec = _spec("dag-resend", [_node("a")])
        with self.assertRaises(DagError):
            dag_dispatch.dispatch_dag(spec, backend=FlakyBackend(fail={"a": [DagError("x", status=409)]}))
        with self.assertRaises(DagError) as ctx:
            dag_dispatch.dispatch_dag(spec, backend=FlakyBackend())
        self.assertEqual(ctx.exception.status, 429)
        self.assertGreater(ctx.exception.extra["retry_after"], 0)
        for attempt in (2, 3):
            with store.lock:
                store.state["dags"]["dag-resend"]["failed_s"] = 0.0           # the backoff has passed
            with self.assertRaises(DagError):
                dag_dispatch.dispatch_dag(spec, backend=FlakyBackend(fail={"a": [DagError("x", status=409)]}))
            self.assertEqual(store.state["dags"]["dag-resend"]["attempts"], attempt)
        with store.lock:
            store.state["dags"]["dag-resend"]["failed_s"] = 0.0
        with self.assertRaises(DagError) as ctx:
            dag_dispatch.dispatch_dag(spec, backend=FlakyBackend())
        self.assertEqual(ctx.exception.status, 429)
        self.assertIn("new dag_id", str(ctx.exception))

    def test_remote_placement_ids_are_stable_per_node(self):
        self.assertEqual(dag_dispatch.remote_thread_id("d1", "n1"), dag_dispatch.remote_thread_id("d1", "n1"))
        self.assertNotEqual(dag_dispatch.remote_thread_id("d1", "n1"), dag_dispatch.remote_thread_id("d1", "n2"))
        self.assertNotEqual(dag_dispatch.remote_thread_id("d1", "n1"), dag_dispatch.remote_thread_id("d2", "n1"))


class StartBursts(_Env):
    def test_a_wide_wave_starts_at_most_start_burst_per_round_and_each_thread_once(self):
        startwhen.START_BURST = 10
        out = dag_dispatch.dispatch_dag(_spec("dag-wide", [_node(f"w{i}") for i in range(25)]), backend=FlakyBackend())
        self.assertEqual(len(self.runs), 10)                                   # the commit: one burst
        self.assertEqual(len(startwhen.due()), 10)                             # next round
        self.assertEqual(len(startwhen.due()), 5)
        self.assertEqual(startwhen.due(), [])
        self.assertEqual(sorted(self.runs), sorted(out["threads"]))           # every thread started exactly once

    def test_concurrent_completions_start_the_join_exactly_once(self):
        out = dag_dispatch.dispatch_dag(_spec("dag-join", [_node("a"), _node("b"), _node("j", ["a", "b"])]),
                                        backend=FlakyBackend())
        n2t = out["node_to_thread"]
        with store.lock:                                                       # a and b ran and were accepted
            for nid in ("a", "b"):
                t = store.state["threads"][n2t[nid]]
                t.pop("startWhen", None)
                t["status"] = "done"
        startwhen.START_BURST = 10
        gate = threading.Barrier(8)

        def round_() -> None:
            gate.wait()
            startwhen.due()
        ts = [threading.Thread(target=round_) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        self.assertEqual(self.runs, [n2t["j"]])


# ---- stuck waiting gates / partial failure policy -------------------------------------------------------------------

class FailurePolicy(_Env):
    def _diamond(self, dag_id: str, **extra: Any) -> dict[str, str]:
        nodes = [_node("a"), _node("b", ["a"]), _node("c", ["a"]), _node("d", ["b", "c"]), _node("e")]
        return dag_dispatch.dispatch_dag(_spec(dag_id, nodes, **extra), backend=FlakyBackend())["node_to_thread"]

    def test_a_discarded_node_counts_as_failed_and_its_dependents_show_failed_not_waiting(self):
        n2t = self._diamond("dag-block")
        self.assertTrue(startwhen.discard(n2t["b"], "user"))
        startwhen.due()
        status = dag_dispatch.dag_status("dag-block")
        self.assertEqual(status["nodes"]["b"]["state"], "discarded")
        self.assertEqual(status["nodes"]["d"]["state"], "failed")              # no silent forever-waiting gate
        self.assertEqual(status["failed_nodes"], 2)
        self.assertEqual(status["finished_nodes"], 0)
        self.assertFalse(status["complete"])
        self.assertEqual(status["outcome"], "degraded")                        # a, c, e can still go on

    def test_block_policy_keeps_independent_branches_waiting(self):
        n2t = self._diamond("dag-keep")
        startwhen.discard(n2t["b"], "user")
        startwhen.due()
        self.assertEqual(dag_dispatch.reconcile()["cancelled"], {})
        for nid in ("a", "c", "e"):
            self.assertIsNotNone(startwhen.waiting(store.state["threads"][n2t[nid]]), nid)

    def test_cancel_policy_discards_every_waiting_node_once(self):
        n2t = self._diamond("dag-cancel", on_failure="cancel")
        startwhen.discard(n2t["b"], "user")
        startwhen.due()
        done = dag_dispatch.reconcile()
        self.assertEqual(sorted(done["cancelled"]["dag-cancel"]), sorted(n2t[n] for n in ("a", "c", "d", "e")))
        status = dag_dispatch.dag_status("dag-cancel")
        self.assertEqual(status["outcome"], "cancelled")
        self.assertEqual(status["cancelled"]["because"], ["b", "d"])
        self.assertEqual(dag_dispatch.reconcile()["cancelled"], {})             # once

    def test_a_dag_whose_nodes_all_succeed_is_succeeded_and_marked_finished(self):
        n2t = dag_dispatch.dispatch_dag(_spec("dag-ok", [_node("a"), _node("b", ["a"])]),
                                        backend=FlakyBackend())["node_to_thread"]
        with store.lock:
            for tid in n2t.values():
                store.state["threads"][tid].pop("startWhen", None)
                store.state["threads"][tid]["status"] = "done"
        dag_dispatch.reconcile()
        self.assertEqual(dag_dispatch.dag_status("dag-ok")["outcome"], "succeeded")
        self.assertTrue(store.state["dags"]["dag-ok"]["finished"])


# ---- state drift on restart / crash reconciliation ------------------------------------------------------------------

class RestartReconciliation(_Env):
    def _half_made(self, dag_id: str, *, boot: str, lease_s: float) -> list[str]:
        """What a process leaves when it dies mid-dispatch: a pending record and two held nodes."""
        be = BoardDispatchBackend()
        plan = validate_and_plan(_spec(dag_id, [_node("a"), _node("b", ["a"]), _node("c", ["b"])]))
        a = be.create_local_thread(plan["nodes"][0], dag_id=dag_id, start_when=[], actor="user")
        b = be.create_local_thread(plan["nodes"][1], dag_id=dag_id, start_when=[{"thread": a, "is": "goal_reached"}],
                                   actor="user")
        with store.lock:
            store.state["dags"][dag_id] = {"dag_id": dag_id, "topic": "t", "created_at": store.now(),
                                           "created_s": lease_s, "by": "user", "pending": True, "boot": boot,
                                           "lease_s": lease_s, "fingerprint": "f", "attempts": 1,
                                           "on_failure": "block", "waves": [], "nodes": {
                                               "a": {"thread": a, "target": "local"},
                                               "b": {"thread": b, "target": "local"}}}
        return [a, b]

    def test_a_dispatch_cut_off_by_a_restart_is_rolled_back_and_its_id_freed_for_a_resend(self):
        tids = self._half_made("dag-crash", boot="a-process-that-died", lease_s=time.time())
        done = dag_dispatch.reconcile()
        self.assertEqual(sorted(done["rolled_back"]["dag-crash"]), sorted(tids))
        rec = store.state["dags"]["dag-crash"]
        self.assertFalse(rec["pending"])
        self.assertTrue(rec["rolled_back"])
        self.assertIn("cut off", rec["error"])
        for tid in tids:
            self.assertTrue(store.state["threads"][tid]["discarded"])
            self.assertEqual(_queued(tid), [])
        self.assertEqual(dag_dispatch.dag_status("dag-crash")["outcome"], "rolled_back")
        with store.lock:
            rec["failed_s"] = 0.0
        out = dag_dispatch.dispatch_dag(_spec("dag-crash", [_node("a")]), backend=FlakyBackend())
        self.assertTrue(out["ok"])

    def test_a_dispatch_pending_past_its_lease_in_this_process_is_rolled_back(self):
        tids = self._half_made("dag-stale", boot=dag_dispatch.BOOT,
                               lease_s=time.time() - dag_dispatch.PENDING_LEASE_S - 1)
        self.assertEqual(sorted(dag_dispatch.reconcile()["rolled_back"]["dag-stale"]), sorted(tids))

    def test_a_live_dispatch_of_this_process_is_left_alone(self):
        tids = self._half_made("dag-live", boot=dag_dispatch.BOOT, lease_s=time.time())
        done = dag_dispatch.reconcile()
        self.assertEqual(done, {"rolled_back": {}, "strays": [], "cancelled": {}})
        for tid in tids:
            self.assertIn("dagHold", store.state["threads"][tid])

    def test_a_held_node_whose_dispatch_record_is_gone_is_discarded(self):
        tids = self._half_made("dag-stray", boot="gone", lease_s=time.time())
        with store.lock:
            del store.state["dags"]["dag-stray"]
        self.assertEqual(sorted(dag_dispatch.reconcile()["strays"]), sorted(tids))
        self.assertTrue(all(store.state["threads"][t]["discarded"] for t in tids))

    def test_reconcile_is_idempotent(self):
        self._half_made("dag-twice-crash", boot="dead", lease_s=time.time())
        dag_dispatch.reconcile()
        self.assertEqual(dag_dispatch.reconcile(), {"rolled_back": {}, "strays": [], "cancelled": {}})

    def test_pruning_keeps_pending_dispatches_and_drops_finished_records_first(self):
        box: dict[str, dict[str, Any]] = {}
        for i in range(dag_dispatch.MAX_DAGS_KEPT + 5):
            box[f"d{i:03}"] = {"dag_id": f"d{i:03}", "created_at": f"2026-01-01T00:00:{i % 60:02}Z-{i:03}",
                               **({"pending": True} if i < 3 else {}), **({"finished": "x"} if i >= 100 else {})}
        dag_dispatch._prune(box)
        self.assertEqual(len(box), dag_dispatch.MAX_DAGS_KEPT)
        self.assertTrue(all(f"d{i:03}" in box for i in range(3)))              # a dispatch in flight is never dropped
        self.assertTrue(all(f"d{i:03}" not in box for i in range(100, 105)))   # finished ones go first


# ---- per-task repository passthrough (board/experiments/adapters.py) ------------------------------------------------

class ExperimentRepoPassthrough(unittest.TestCase):
    def test_each_tasks_repo_reaches_its_cloud_node_and_a_task_folder_wins(self):
        from board.experiments.adapters import AdapterError, build_dag_payload
        from board.experiments.spec import spec_from_dict
        spec = spec_from_dict({
            "id": "E-501", "title": "repo passthrough", "hypothesis": "cloud nodes carry their repository",
            "design": "bundle", "bundle_factors": ["model"],
            "arms": {"cloud": {"engine": "claude", "model": "sonnet", "size": "small", "cloud": True,
                               "repo": "acme/default"},
                     "other": {"engine": "claude", "model": "opus", "size": "small"}},
            "workload": {"task_count": 3, "repeats": 1}, "primary": "pass rate", "rule": "confirm",
            "budget": {"usd": 0.0, "window_share": 0.0, "gh_calls": 0, "boards": 1, "hours": 1.0}})
        tasks: list[dict[str, Any]] = [{"id": "t1", "prompt": "one", "repo": "acme/one", "repos": ["acme/lib"]},
                 {"id": "t2", "prompt": "two"},
                 {"id": "t3", "prompt": "three", "cwd": str(WORK), "repo": "acme/ignored"}]
        payload = build_dag_payload(spec, "cloud", spec.arms["cloud"], tasks)
        by = {n["task_id"]: n for n in payload["nodes"]}
        self.assertEqual(by["t1"]["repo"], "acme/one")
        self.assertEqual(by["t1"]["repos"], ["acme/lib"])
        self.assertEqual(by["t2"]["repo"], "acme/default")                     # the arm's repository by default
        self.assertEqual(by["t3"]["cwd"], str(WORK))
        self.assertNotIn("repo", by["t3"])
        plan = validate_and_plan(payload)
        self.assertEqual({n["task_id"]: n["repo"] for n in plan["nodes"]},
                         {"t1": "acme/one", "t2": "acme/default", "t3": ""})
        with self.assertRaises(AdapterError):
            build_dag_payload(spec, "cloud", spec.arms["cloud"], [{"id": "x", "prompt": "p", "repos": "acme/x"}])


# ---- the threads/new fallback of HttpDagAdapter: all or nothing ----------------------------------------------------

class InProcessAdapter:
    """HttpDagAdapter whose requests go to this process's real board handler (real_post: a real HTTP server with the
    page's cookie); fail_new_at: the n-th /api/threads/new (1-based) is answered 500, as a board that fails part-way."""

    @staticmethod
    def make(fail_new_at: int = 0):
        from board.experiments.adapters import HttpDagAdapter

        class _A(HttpDagAdapter):
            def __init__(self) -> None:
                super().__init__("", name="board-1")
                self.calls: list[tuple[str, dict[str, Any]]] = []
                self.news = 0

            def request(self, method: str, path: str, payload: Any = None, *, url: str = "") -> tuple[int, Any]:
                self.calls.append((path, dict(payload or {})))
                if path == "/api/threads/new":
                    self.news += 1
                    if self.news == fail_new_at:
                        return 500, {"error": "the board failed while making this thread"}
                return _post(path, payload)
        return _A()


def _fallback_payload(n_waves: int = 3) -> dict[str, Any]:
    from board.experiments.adapters import build_dag_payload
    from board.experiments.spec import spec_from_dict
    spec = spec_from_dict({
        "id": "E-601", "title": "fallback", "hypothesis": "the fallback is all or nothing", "design": "bundle",
        "bundle_factors": ["model"],
        "arms": {"a": {"engine": "fixture-agent", "model": "fixture-small/turns:1", "size": "small"},
                 "b": {"engine": "fixture-agent", "model": "fixture-large/turns:1", "size": "small"}},
        "workload": {"task_count": 4, "repeats": 1}, "primary": "pass rate", "rule": "confirm",
        "budget": {"usd": 0.0, "window_share": 0.0, "gh_calls": 0, "boards": 1, "hours": 1.0}})
    tasks: list[dict[str, Any]] = [{"id": "t1", "prompt": "one", "cwd": str(WORK)}, {"id": "t2", "prompt": "two", "cwd": str(WORK)},
             {"id": "t3", "prompt": "three", "cwd": str(WORK), "depends_on": ["t1"]},
             {"id": "t4", "prompt": "four", "cwd": str(WORK)}]
    arm = {**spec.arms["a"], "max_wave_width": 2}                           # t4 is staggered into wave 1
    return build_dag_payload(spec, "a", arm, tasks)


class FallbackAllOrNothing(_Env):
    def test_a_node_failing_part_way_discards_every_thread_the_fallback_made(self):
        from board.experiments.adapters import AdapterError
        adapter = InProcessAdapter.make(fail_new_at=3)
        with self.assertRaises(AdapterError) as ctx:
            adapter._dispatch_by_waves(_fallback_payload())
        self.assertIn("rolled back 2 of 2 thread(s) made", str(ctx.exception))
        made = [c for c in adapter.calls if c[0] == "/api/threads/new"]
        self.assertEqual(len(made), 3)
        self.assertTrue(all(c[1]["start_when"] for c in made))                 # every node was made waiting
        discards = [c[1]["thread"] for c in adapter.calls
                    if c[0] == "/api/threads/start-when" and c[1]["action"] == "discard"]
        self.assertEqual(len(discards), 2)
        for tid in discards:
            t = store.state["threads"][tid]
            self.assertTrue(t["discarded"], tid)
            self.assertEqual(_queued(tid), [])
        self.assertEqual(self.runs, [])                                         # nothing of it ever ran

    def test_a_complete_fallback_starts_only_its_first_wave_and_chains_the_rest(self):
        adapter = InProcessAdapter.make()
        out = adapter._dispatch_by_waves(_fallback_payload())
        n2t = {k.split(":")[1]: v["thread"] for k, v in out.items()}
        self.assertEqual(sorted(self.runs), sorted([n2t["t1"], n2t["t2"]]))    # the commit started wave 0 only
        with store.lock:
            t3 = store.state["threads"][n2t["t3"]]["startWhen"]["conds"]
            t4 = store.state["threads"][n2t["t4"]]["startWhen"]["conds"]
        self.assertEqual([(c["thread"], c["is"]) for c in t3], [(n2t["t1"], "goal_reached")])
        self.assertEqual(sorted((c["thread"], c["is"]) for c in t4),           # the stagger, without a blocking wait
                         sorted([(n2t["t1"], "answered"), (n2t["t2"], "answered")]))

    def test_a_thread_that_cannot_be_discarded_is_named_in_the_error(self):
        from board.experiments.adapters import AdapterError
        adapter = InProcessAdapter.make(fail_new_at=2)
        original = adapter.request

        def refuse_discard(method: str, path: str, payload: Any = None, *, url: str = "") -> tuple[int, Any]:
            if path == "/api/threads/start-when" and (payload or {}).get("action") == "discard":
                return 409, {"error": "it has started"}
            return original(method, path, payload, url=url)
        adapter.request = refuse_discard                                        # type: ignore[method-assign]
        with self.assertRaises(AdapterError) as ctx:
            adapter._dispatch_by_waves(_fallback_payload())
        first = next(c[1] for c in adapter.calls if c[0] == "/api/threads/new")
        self.assertIn("rolled back 0 of 1", str(ctx.exception))
        self.assertIn("could not discard", str(ctx.exception))
        self.assertTrue(first["start_when"][0]["at"])


# ---- orphaned remote nodes: taken back at once, then by reconcile until gone ----------------------------------------

class RemoteBackend(FlakyBackend):
    """Places remote nodes (as a peer would) and takes them back: retire[attempt] says whether that try is acked."""

    supports_cross_board_waits = True

    def __init__(self, retire_ok: list[bool], **kw: Any) -> None:
        super().__init__(**kw)
        self.retire_ok = list(retire_ok)
        self.retired: list[tuple[str, int]] = []

    def place_remote_thread(self, node, *, dag_id, actor):
        return {"thread": dag_dispatch.remote_thread_id(dag_id, node["id"]), "board": node["target"], "delivered": True}

    def retire_remote(self, entry, *, why, attempt):
        self.retired.append((str(entry["thread"]), attempt))
        if not self.retire_ok:
            raise OSError("peer unreachable")
        return self.retire_ok.pop(0)


class OrphanedRemoteRollback(_Env):
    def _spec(self, dag_id: str) -> dict[str, Any]:
        return _spec(dag_id, [_node("r", target_board="peer-a"), _node("l"), _node("m", ["l"])])

    def test_a_rollback_retires_its_remote_node_at_once_when_the_peer_acks(self):
        be = RemoteBackend([True], fail={"m": [DagError("node m: refused", status=409)]})
        with self.assertRaises(DagError) as ctx:
            dag_dispatch.dispatch_dag(self._spec("dag-orphan-ok"), backend=be)
        entry = store.state["dags"]["dag-orphan-ok"]["orphaned_remote"][0]
        self.assertEqual(be.retired, [(entry["thread"], 1)])
        self.assertTrue(entry["removed"])
        self.assertEqual(ctx.exception.extra["partial"]["orphaned_remote"][0]["thread"], entry["thread"])
        self.assertNotIn("retired_remote", dag_dispatch.reconcile())            # nothing left to retire

    def test_reconcile_retries_an_orphaned_remote_node_with_backoff_until_it_is_gone(self):
        be = RemoteBackend([False, False], fail={"m": [DagError("node m: refused", status=409)]})
        with self.assertRaises(DagError):
            dag_dispatch.dispatch_dag(self._spec("dag-orphan-retry"), backend=be)
        entry = store.state["dags"]["dag-orphan-retry"]["orphaned_remote"][0]
        self.assertEqual(entry["attempts"], 1)
        self.assertNotIn("removed", entry)
        t0 = float(entry["next_s"])
        dag_dispatch.reconcile(t0 - 1, backend=be)                              # before its backoff: not tried
        self.assertEqual(len(be.retired), 1)
        dag_dispatch.reconcile(t0, backend=be)                                   # refused again: backoff doubles
        self.assertEqual(entry["attempts"], 2)
        self.assertAlmostEqual(float(entry["next_s"]) - t0, 2 * dag_dispatch.ORPHAN_BACKOFF_S, places=3)
        with store.lock:                                                        # a pruned-first pass keeps it
            self.assertFalse(dag_dispatch._terminal(store.state["dags"]["dag-orphan-retry"]))
        be.retire_ok = []                                                       # the peer is unreachable: an error
        dag_dispatch.reconcile(float(entry["next_s"]), backend=be)
        self.assertEqual(entry["attempts"], 3)
        self.assertIn("peer unreachable", entry["last_error"])
        be.retire_ok = [True]
        done = dag_dispatch.reconcile(float(entry["next_s"]), backend=be)
        self.assertEqual(done["retired_remote"], [f"peer-a/{entry['thread']}"])
        self.assertTrue(entry["removed"])
        self.assertEqual([a for _, a in be.retired], [1, 2, 3, 4])
        dag_dispatch.reconcile(time.time() + 10 * dag_dispatch.ORPHAN_BACKOFF_MAX_S, backend=be)
        self.assertEqual(len(be.retired), 4)                                    # gone: never tried again
        self.assertTrue(dag_dispatch.dag_status("dag-orphan-retry")["orphaned_remote"][0]["removed"])

    def test_the_backoff_is_capped(self):
        entry: dict[str, Any] = {"board": "peer-a", "thread": "x-dag-1", "attempts": 20}
        dag_dispatch._retire_one(RemoteBackend([False]), "d", entry, 1000.0)
        self.assertEqual(entry["next_s"], 1000.0 + dag_dispatch.ORPHAN_BACKOFF_MAX_S)


class PeerRejectsFirstDelete:
    """A peer board: acks every command except the first thread.delete, which it rejects."""

    def __init__(self) -> None:
        self.delivered: list[tuple[str, str, str]] = []
        self.deletes = 0

    def deliver(self, target: PeerTarget, item: dict[str, Any]) -> TransportResult:
        cmd = _outbox_command_body(item)
        self.delivered.append((target.board_id, str(cmd.get("thread_id")), str(cmd.get("op"))))
        if cmd.get("op") == "thread.delete":
            self.deletes += 1
            if self.deletes == 1:
                return TransportResult("rejected", 403, {}, error="not yet")
        return TransportResult("acked", 200, {})

    def pull_changes(self, target: PeerTarget, after_seq: int, limit: int = 200) -> ChangesPage:
        return ChangesPage(target.board_id, [], after_seq)

    def fetch_thread_messages(self, target, thread_id, limit=100, before=None):
        return {"messages": []}

    def fetch_quota_digest(self, target: PeerTarget) -> dict[str, Any] | None:
        return None


class RealFederationRetire(_Env):
    def test_the_board_backend_retires_through_a_real_outbox_until_the_peer_acks(self):
        kid, priv, _ = generate_keypair(issuer="master")
        peers = {"peer-a": {"carrier": "direct", "url": "http://127.0.0.1:9/peer-a", "key_id": kid,
                            "private_key_b64": priv, "require_signed_receipts": False}}
        cfg = federation.load_config({"enabled": True, "role": "master", "board_id": "master", "peers": peers},
                                     allow_inline_secrets=True)
        with tempfile.TemporaryDirectory() as tmp:
            transport = PeerRejectsFirstDelete()
            federation._active_runtime = federation.FederationRuntime(
                cfg, SqliteBoardStore(Path(tmp) / "master.db"), transport=transport, reconcile_live_state=False)
            try:
                be = BoardDispatchBackend()
                tid = dag_dispatch.remote_thread_id("dag-real", "r")
                placed = be.place_remote_thread({"id": "r", "target": "peer-a", "title": "remote r", "engine": "claude",
                                                 "first_message": "Do r."}, dag_id="dag-real", actor="user")
                self.assertEqual(placed["thread"], tid)
                again = be.place_remote_thread({"id": "r", "target": "peer-a", "title": "remote r", "engine": "claude",
                                                "first_message": "Do r."}, dag_id="dag-real", actor="user")
                self.assertEqual(again["thread"], tid)
                creates = [d for d in transport.delivered if d[2] == "thread.create"]
                self.assertEqual(len(creates), 1)                              # a retried placement: one thread
                entry = {"board": "peer-a", "thread": tid}
                self.assertFalse(be.retire_remote(entry, why="rolled back", attempt=1))   # the peer rejects it
                self.assertTrue(be.retire_remote(entry, why="rolled back", attempt=2))    # then takes it
                self.assertEqual([d[2] for d in transport.delivered].count("thread.delete"), 2)
                self.assertFalse(be.retire_remote({"board": "nobody", "thread": tid}, why="x", attempt=1))
            finally:
                federation._active_runtime = None


if __name__ == "__main__":
    unittest.main()

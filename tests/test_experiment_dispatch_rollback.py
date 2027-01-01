"""Experiment arm dispatch through /api/threads/new (board/experiments/adapters.py HttpDagAdapter._dispatch_by_waves):
all or nothing. Every node is made waiting, the first wave starts only once every node exists, and a failure part-way
discards every thread already made.

The adapter's requests go to this process's real board handler (real_post: a real HTTP server with the page's cookie)
in an isolated BOARD_DATA, on the zero-cost fixture engine. runs.start_run gets a recorder, the only seam, so no agent
CLI is launched.

Run:  uv run pytest -q tests/test_experiment_dispatch_rollback.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

TMP = Path(tempfile.mkdtemp(prefix="board-exp-rollback-"))
os.environ["BOARD_DATA"] = str(TMP)
os.environ["BOARD_FIXTURE_AGENT"] = "1"       # the zero-cost fixture engine: no agent CLI needs to be installed
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, startwhen, store, web

assert config.DATA == TMP, "tests must never touch the real data folder"

sys.path.insert(0, str(Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)
WORK = Path(tempfile.mkdtemp(prefix="board-exp-rollback-work-"))


def _queued(tid: str) -> list[dict[str, Any]]:
    with store.lock:
        return [m for m in store.state["messages"] if m["thread"] == tid and m.get("state") in ("queued", "running")]


class _Env(unittest.TestCase):
    def setUp(self):
        self._saved = startwhen.runs.start_run
        self.runs: list[str] = []
        self.runs_lock = threading.Lock()

        def record_run(tid: str, msg: dict[str, Any]) -> None:
            with self.runs_lock:
                self.runs.append(tid)
        startwhen.runs.start_run = record_run

    def tearDown(self):
        startwhen.runs.start_run = self._saved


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


def _fallback_payload() -> dict[str, Any]:
    from board.experiments.adapters import build_dag_payload
    from board.experiments.spec import spec_from_dict
    spec = spec_from_dict({
        "id": "E-601", "title": "fallback", "hypothesis": "the fallback is all or nothing", "design": "bundle",
        "bundle_factors": ["model"],
        "arms": {"a": {"engine": "fixture-agent", "model": "fixture-small/turns:1", "size": "small"},
                 "b": {"engine": "fixture-agent", "model": "fixture-large/turns:1", "size": "small"}},
        "workload": {"task_count": 4, "repeats": 1}, "primary": "pass rate", "rule": "confirm",
        "budget": {"usd": 0.0, "window_share": 0.0, "gh_calls": 0, "boards": 1, "hours": 1.0}})
    tasks: list[dict[str, Any]] = [
        {"id": "t1", "prompt": "one", "cwd": str(WORK)}, {"id": "t2", "prompt": "two", "cwd": str(WORK)},
        {"id": "t3", "prompt": "three", "cwd": str(WORK), "depends_on": ["t1"]},
        {"id": "t4", "prompt": "four", "cwd": str(WORK)}]
    arm = {**spec.arms["a"], "max_wave_width": 2}                           # t4 is staggered into wave 1
    return build_dag_payload(spec, "a", arm, tasks)


class ThreadsNewDispatchAllOrNothing(_Env):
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


if __name__ == "__main__":
    unittest.main()

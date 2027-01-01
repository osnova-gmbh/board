"""Live page updates on a big board: a one-thread save pushes only that thread, a page that connects gets the
mirror without a rebuild, the background writer compares only the named threads' rows, saves in a burst share one
write, and finished threads keep a short decision index.

Every check runs on the real store, feed and board.db in an isolated data folder; the scale checks use a board of
2,000 threads, 15,000 messages and 10,000 permissions.
"""
from __future__ import annotations

import atexit
import copy
import json
import os
import pathlib
import queue
import shutil
import sys
import tempfile
import time
import unittest
from typing import Any

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-live-update-"))
atexit.register(shutil.rmtree, TMP, True)
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_CANARY"] = "0"
os.environ["BOARD_CLEANUP"] = "0"
os.environ["BOARD_SELF_UPDATE"] = "0"
os.environ["BOARD_NO_BROWSER"] = "1"
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, payload, store

assert config.DATA == TMP / "data", "tests must never touch the real data folder"

OLD = "2026-12-01T10:00:00Z"
CPU_IDLE_WORKLOAD_MS = 15.0


def _cpu_slowdown() -> float:
    """How much slower than an unloaded dev machine this one is now (never below 1x): budgets scale with it."""
    best = float("inf")
    for _ in range(9):
        t0 = time.perf_counter()
        sum(i * i for i in range(300_000))
        best = min(best, (time.perf_counter() - t0) * 1000)
    return max(1.0, best / CPU_IDLE_WORKLOAD_MS)


def _board(n_threads: int, n_messages: int, n_perms: int, *, active: int = 40) -> dict[str, Any]:
    threads: dict[str, Any] = {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "driver": "board",
                                        "run": "idle", "updated": OLD, "created": OLD}}
    for i in range(n_threads):
        tid = f"T{i:04d}"
        done = i < n_threads - active
        threads[tid] = {
            "id": tid, "title": f"Thread {i}", "goal": "goal " * 20, "status": "done" if done else "need",
            "driver": "board", "run": "idle", "updated": OLD, "created": OLD, "engine": "codex", "episodeId": tid,
            "decisionRevision": 2, "complete": False, "options": [{"label": "go", "text": "Go", "rec": True}],
            "lastDecision": {"kind": "answer", "at": OLD, "n": 1},
            "decisionPoints": {f"p{j}": {"at": OLD, "source": "engine", "decision": "continue"} for j in range(8)},
            "tokens": {"in": 1000, "out": 200, "cost": 0.12},
        }
    tids = [t for t in threads if t != "ORCH"]
    messages = [{"id": f"m{i}", "thread": tids[i % len(tids)], "text": "request " * 20, "answer": "answer " * 100,
                 "at": OLD, "answeredAt": OLD, "state": "answered", "principal": "user", "summary": "done",
                 "tokens": 1234, "cost": 0.5, "auto": False} for i in range(n_messages)]
    perms = [{"id": f"p{i}", "thread": tids[i % len(tids)], "tool": "Bash", "state": "allowed", "auto": i % 4 == 0,
              "at": OLD, "by": "policy", "input": {"command": "ls"}} for i in range(n_perms)]
    return {"threads": threads, "messages": messages, "permissions": perms, "alwaysAllowed": {}, "batches": {}}


def _apply(page: dict[str, Any] | None, d: dict[str, Any]) -> dict[str, Any]:
    """static/board.js applyPush, for the parts compared here."""
    if d.get("full"):
        return {k: copy.deepcopy(d.get(k)) for k in ("threads", "messages", "permissions", "alwaysAllowed",
                                                       "batches", "tabCounts")}
    assert page is not None
    out = dict(page)
    if "threads" in d:
        th = dict(page["threads"])
        th.update(d["threads"].get("set") or {})
        for k in d["threads"].get("del") or []:
            th.pop(k, None)
        out["threads"] = th
    for k in ("messages", "permissions"):
        part = d.get(k)
        if not part:
            continue
        by = {str(x["id"]): x for x in page[k]}
        added = []
        for x in part.get("set") or []:
            if str(x["id"]) not in by:
                added.append(str(x["id"]))
            by[str(x["id"])] = x
        if "order" in part:
            out[k] = [by[str(i)] for i in part["order"] if str(i) in by]
        else:
            out[k] = [by[str(x["id"])] for x in page[k]] + [by[i] for i in added]
    for k in ("alwaysAllowed", "batches", "tabCounts"):
        if k in d:
            out[k] = d[k]
    return out


def _fresh_page(state: dict[str, Any]) -> dict[str, Any]:
    f = payload.Feed(lazy=True)
    f.update(state)
    return json.loads(f.full())


def _same_page(test: unittest.TestCase, got: dict[str, Any], want: dict[str, Any]) -> None:
    test.assertEqual(got["threads"], want["threads"])
    test.assertEqual({m["id"]: m for m in got["messages"]}, {m["id"]: m for m in want["messages"]})
    test.assertEqual({p["id"]: p for p in got["permissions"]}, {p["id"]: p for p in want["permissions"]})
    test.assertEqual(got["tabCounts"], want["tabCounts"])
    test.assertEqual(got["alwaysAllowed"], want["alwaysAllowed"])
    test.assertEqual(got["batches"], want["batches"])


class _StoreCase(unittest.TestCase):
    """Swaps in a board of its own for the test and puts the module's state back afterwards."""

    def setUp(self) -> None:
        self._saved = (copy.deepcopy(store.state), store.background, store.RECONCILE_S, store.FULL_SNAPSHOT_S,
                       store._committed)
        store.background = True                      # saves mark the state dirty; no writer thread unless a test starts it
        store.RECONCILE_S = 3600.0                   # the follow-up full push must not interfere with what a test checks
        payload.feed.__init__(lazy=True)

    def tearDown(self) -> None:
        store._reconcile_cancel()
        state, store.background, store.RECONCILE_S, store.FULL_SNAPSHOT_S, store._committed = self._saved
        store.state.clear()
        store.state.update(state)
        payload.feed.__init__(lazy=True)

    def use(self, board: dict[str, Any]) -> None:
        with store.lock:
            store.state.clear()
            store.state.update(board)


class IncrementalPushTests(_StoreCase):
    def _drain(self, q: queue.Queue[str], page: dict[str, Any] | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        got = []
        while True:
            try:
                d = json.loads(q.get_nowait())
            except queue.Empty:
                break
            got.append(d)
            page = _apply(page, d)
        assert page is not None
        return page, got

    def test_one_thread_saves_leave_the_page_as_a_full_rebuild_would(self) -> None:
        self.use(_board(60, 400, 200, active=12))
        with store.lock:
            q = payload.feed.subscribe(store.state)
        page, _ = self._drain(q, None)
        st = store.state
        last = "T0059"

        steps: list[tuple[str, Any]] = [
            ("rename", lambda: st["threads"][last].update(title="renamed")),
            ("pin", lambda: st["threads"][last].update(pinned=store.now())),
            ("new message", lambda: st["messages"].append(
                {"id": "new1", "thread": last, "text": "go on", "state": "queued", "principal": "user",
                 "at": store.now()})),
            ("a card waits", lambda: st["permissions"].append(
                {"id": "card1", "thread": last, "tool": "Bash", "state": "waiting", "at": store.now(), "by": ""})),
            ("card answered", lambda: st["permissions"][-1].update(state="allowed", by="you")),
            ("snoozed", lambda: st["threads"][last].update(snoozeUntil="2099-01-01T00:00:00Z")),
            ("woken", lambda: st["threads"][last].pop("snoozeUntil")),
            ("closed", lambda: st["threads"][last].update(status="done", updated=store.now())),
            ("always allowed", lambda: st["alwaysAllowed"].update({"tools": {"Read": True}})),
        ]
        for label, change in steps:
            with self.subTest(step=label):
                with store.lock:
                    change()
                    before_full = payload.feed.seq
                store.save_and_push(tids=(last,))
                page, pushes = self._drain(q, page)
                self.assertTrue(all(not p.get("full") for p in pushes), label)
                self.assertGreaterEqual(payload.feed.seq, before_full)
                with store.lock:
                    _same_page(self, page, _fresh_page(store.state))

    def test_reopening_a_done_thread_shows_its_row_and_corrects_the_counts(self) -> None:
        self.use(_board(30, 120, 30, active=5))
        with store.lock:
            q = payload.feed.subscribe(store.state)
        page, _ = self._drain(q, None)
        with store.lock:
            store.state["threads"]["T0001"].update(status="need", needs="reopened", updated=store.now())
        store.save_and_push(tids="T0001")
        page, _ = self._drain(q, page)
        self.assertIn("T0001", page["threads"])
        with store.lock:
            _same_page(self, page, _fresh_page(store.state))

    def test_saves_without_tids_still_rebuild_everything(self) -> None:
        self.use(_board(20, 60, 20, active=6))
        with store.lock:
            q = payload.feed.subscribe(store.state)
        page, _ = self._drain(q, None)
        with store.lock:                      # two threads change, the save names none: both reach the page
            store.state["threads"]["T0019"]["title"] = "a"
            store.state["threads"]["T0018"]["title"] = "b"
        store.save_and_push()
        page, _ = self._drain(q, page)
        self.assertEqual(page["threads"]["T0019"]["title"], "a")
        self.assertEqual(page["threads"]["T0018"]["title"], "b")

    def test_a_change_outside_the_named_threads_reaches_the_page_with_the_reconcile(self) -> None:
        self.use(_board(20, 60, 20, active=6))
        store.RECONCILE_S = 0.05
        with store.lock:
            q = payload.feed.subscribe(store.state)
        page, _ = self._drain(q, None)
        with store.lock:
            store.state["threads"]["T0019"]["title"] = "named"
            store.state["threads"]["T0018"]["title"] = "not named"
        store.save_and_push(tids=("T0019",))
        page, _ = self._drain(q, page)
        self.assertEqual(page["threads"]["T0019"]["title"], "named")
        deadline = time.time() + 5
        while page["threads"]["T0018"]["title"] != "not named" and time.time() < deadline:
            time.sleep(0.02)
            page, _ = self._drain(q, page)
        self.assertEqual(page["threads"]["T0018"]["title"], "not named")

    def test_thread_tabs_follow_the_mirror_without_reading_its_json(self) -> None:
        self.use(_board(20, 60, 20, active=6))
        with store.lock:
            q = payload.feed.subscribe(store.state)
        self._drain(q, None)
        self.assertEqual(payload.feed.thread_tabs, {tid: json.loads(txt)["tab"]
                                                    for tid, txt in payload.feed.threads.items()})
        with store.lock:
            store.state["threads"]["T0019"]["snoozeUntil"] = "2099-01-01T00:00:00Z"
        store.save_and_push(tids=("T0019",))
        self.assertEqual(payload.feed.thread_tabs["T0019"], "waiting")
        self.assertEqual(payload.feed.thread_tabs, {tid: json.loads(txt)["tab"]
                                                    for tid, txt in payload.feed.threads.items()})


class WarmSubscribeTests(_StoreCase):
    def test_a_page_connecting_to_a_ready_mirror_gets_it_without_a_rebuild(self) -> None:
        self.use(_board(40, 200, 80, active=10))
        feed = payload.Feed(lazy=True)
        builds = []
        real_update = feed.update

        def counted(state: dict[str, Any], **kw: Any) -> str:
            builds.append(1)
            return real_update(state, **kw)
        feed.update = counted  # type: ignore[method-assign]
        with store.lock:
            q1 = feed.subscribe(store.state)
            self.assertEqual(len(builds), 1)            # the first page builds the mirror
            store.state["threads"]["T0039"]["title"] = "changed"
            feed.publish_threads(store.state, ("T0039",))
            q2 = feed.subscribe(store.state)            # the second gets it as it is
            self.assertEqual(len(builds), 1)
            want = _fresh_page(store.state)
        first = json.loads(q2.get_nowait())
        self.assertTrue(first["full"])
        _same_page(self, _apply(None, first), want)
        self.assertTrue(json.loads(q1.get_nowait())["full"])

    def test_a_mirror_left_without_pages_is_rebuilt_for_the_next_one(self) -> None:
        self.use(_board(10, 30, 10, active=4))
        feed = payload.Feed(lazy=True)
        with store.lock:
            q = feed.subscribe(store.state)
            feed.unsubscribe(q)
            store.state["threads"]["T0009"]["title"] = "while nobody watched"
            feed.publish(store.state)                   # nobody listens: the mirror is marked stale
            self.assertFalse(feed.ready)
            q = feed.subscribe(store.state)
        page = _apply(None, json.loads(q.get_nowait()))
        self.assertEqual(page["threads"]["T0009"]["title"], "while nobody watched")


def _json_exact(x: Any) -> str:
    """JSON tells true, 1 and 1.0 apart: the snapshot must hold exactly what the state holds."""
    return json.dumps(x, sort_keys=True)


class HintedSnapshotTests(_StoreCase):
    def _base(self) -> dict[str, Any]:
        return {
            "threads": {"T1": {"id": "T1", "complete": True, "count": 1, "nested": {"flag": False, "items": [1, True]}},
                        "T2": {"id": "T2", "title": "other", "n": 1}},
            "messages": [{"id": "m1", "thread": "T1", "state": "running", "principal": "user", "auto": True, "score": 1},
                         {"id": "m2", "thread": "T2", "state": "answered", "principal": "user", "score": 1.0},
                         {"id": "m3", "thread": "T2", "state": "answered", "principal": "user", "meta": {"a": [1]}}],
            "permissions": [{"id": "p1", "thread": "T1", "state": "allowed", "auto": True},
                            {"id": "p2", "thread": "T2", "state": "allowed", "auto": False}],
            "alwaysAllowed": {},
        }

    def test_hinted_snapshots_match_full_ones_for_named_and_moved_rows(self) -> None:
        cur = self._base()
        snap = store._snapshot(cur, {})
        mutations = [
            ("bool for int", {"T1"}, lambda: cur["threads"]["T1"].update(count=True)),
            ("float for int", {"T1"}, lambda: cur["messages"][0].update(score=1.0)),
            ("int for bool", {"T1"}, lambda: cur["permissions"][0].update(auto=1)),
            ("nested in place", {"T1"}, lambda: cur["threads"]["T1"]["nested"]["items"].append(1.0)),
            ("nested bool", {"T1"}, lambda: cur["threads"]["T1"]["nested"].update(flag=0)),
            ("row appended", set(), lambda: cur["messages"].append({"id": "m4", "thread": "T2", "state": "queued",
                                                                     "principal": "user"})),
            ("row replaced by another object", set(), lambda: cur["messages"].__setitem__(
                1, {**cur["messages"][1], "score": 1})),
            ("row deleted", set(), lambda: cur["messages"].pop(0)),
            ("thread added", {"T3"}, lambda: cur["threads"].update(T3={"id": "T3", "x": 1})),
            ("thread removed", set(), lambda: cur["threads"].pop("T3")),
            ("other key", set(), lambda: cur["alwaysAllowed"].update(tools={"Read": True})),
            ("nested message", {"T2"}, lambda: cur["messages"][-2]["meta"]["a"].append(True)),
        ]
        for label, hint, change in mutations:
            with self.subTest(step=label):
                change()
                hinted = store._snapshot(cur, snap, frozenset(hint) or frozenset({"nobody"}))
                full = store._snapshot(cur, snap)
                self.assertEqual(_json_exact(hinted), _json_exact(cur), label)
                self.assertEqual(_json_exact(full), _json_exact(cur), label)
                snap = hinted

    def test_unchanged_rows_keep_their_frozen_objects(self) -> None:
        cur = self._base()
        s1 = store._snapshot(cur, {})
        cur["threads"]["T1"]["count"] = 2
        s2 = store._snapshot(cur, s1, frozenset({"T1"}))
        self.assertIs(s2["threads"]["T2"], s1["threads"]["T2"])
        self.assertIsNot(s2["threads"]["T1"], s1["threads"]["T1"])
        self.assertIs(s2["messages"], s1["messages"])
        cur["messages"][0]["score"] = 2
        s3 = store._snapshot(cur, s2, frozenset({"T1"}))
        self.assertIs(s3["messages"][1], s2["messages"][1])
        self.assertEqual(s3["messages"][0]["score"], 2)

    def test_an_unnamed_in_place_change_waits_for_the_next_full_comparison(self) -> None:
        cur = self._base()
        s1 = store._snapshot(cur, {})
        cur["threads"]["T2"]["title"] = "changed without naming T2"
        s2 = store._snapshot(cur, s1, frozenset({"T1"}))
        self.assertEqual(s2["threads"]["T2"]["title"], "other")       # the documented window
        s3 = store._snapshot(cur, s2)
        self.assertEqual(s3["threads"]["T2"]["title"], "changed without naming T2")


class WriterTests(_StoreCase):
    def setUp(self) -> None:
        super().setUp()
        store.background = False
        self.use(_board(30, 200, 60, active=6))
        store.flush(cache=False)                       # board.db holds this board
        store.background = True

    def tearDown(self) -> None:
        store.stop_writer()
        super().tearDown()

    def _db_thread(self, tid: str) -> dict[str, Any]:
        got = store.board_store().read_state()
        assert got is not None
        return got["threads"][tid]

    def test_hinted_flushes_write_named_threads_and_the_full_check_catches_the_rest(self) -> None:
        store.FULL_SNAPSHOT_S = 3600.0
        store.flush(cache=False, hinted=True)          # a full comparison first (none was made by the writer yet)
        with store.lock:
            store.state["threads"]["T0029"]["title"] = "named"
            store.state["threads"]["T0028"]["title"] = "not named"
        store.save_and_push(tids=("T0029",))
        store.flush(cache=False, hinted=True)
        self.assertEqual(self._db_thread("T0029")["title"], "named")
        self.assertNotEqual(self._db_thread("T0028")["title"], "not named")
        store.FULL_SNAPSHOT_S = 0.0
        store.persist(("T0029",))
        store.flush(cache=False, hinted=True)
        self.assertEqual(self._db_thread("T0028")["title"], "not named")

    def test_a_save_without_tids_makes_the_writer_compare_everything(self) -> None:
        store.FULL_SNAPSHOT_S = 3600.0
        store.flush(cache=False, hinted=True)
        with store.lock:
            store.state["threads"]["T0027"]["title"] = "via a plain save"
        store.save_and_push()
        store.flush(cache=False, hinted=True)
        self.assertEqual(self._db_thread("T0027")["title"], "via a plain save")

    def test_a_failed_write_keeps_the_hint_for_the_retry(self) -> None:
        store.FULL_SNAPSHOT_S = 3600.0
        store.flush(cache=False, hinted=True)
        with store.lock:
            store.state["threads"]["T0026"]["title"] = "first"
        store.persist(("T0026",))
        _, hint = store._pending_hint()
        self.assertEqual(hint, frozenset({"T0026"}))
        with store.lock:
            store.state["threads"]["T0025"]["title"] = "second"
        store.persist(("T0025",))
        _, hint = store._pending_hint()             # nothing committed in between: both stay named
        self.assertEqual(hint, frozenset({"T0025", "T0026"}))
        store.flush(cache=False, hinted=True)
        self.assertEqual(self._db_thread("T0026")["title"], "first")
        self.assertEqual(self._db_thread("T0025")["title"], "second")
        self.assertEqual(store._pending_hint()[1], None)

    def test_a_burst_of_saves_shares_a_few_writes(self) -> None:
        commits: list[int] = []

        def hook(repository: Any, snap: Any, prior: Any) -> None:
            commits.append(1)
        store.register_commit_hook(hook)
        try:
            store.start_writer()
            for i in range(20):
                with store.lock:
                    store.state["threads"]["T0029"]["title"] = f"burst {i}"
                store.save_and_push(tids=("T0029",))
            deadline = time.time() + 15
            while time.time() < deadline and not (
                    not store.dirty_pending() and commits and self._db_thread("T0029")["title"] == "burst 19"):
                time.sleep(0.01)
            time.sleep(0.15)                          # settle: catch any unexpected extra write
        finally:
            store.unregister_commit_hook(hook)
        self.assertGreaterEqual(len(commits), 1)
        self.assertLessEqual(len(commits), 6, f"{len(commits)} writes for 20 saves")
        self.assertEqual(self._db_thread("T0029")["title"], "burst 19")


class DecisionIndexTests(_StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.use({"threads": {"ORCH": {"id": "ORCH"}, "T1": {"id": "T1", "status": "done"},
                              "T2": {"id": "T2", "status": "need"}},
                  "messages": [], "permissions": [], "alwaysAllowed": {}, "batches": {}})
        stamp = store.now()
        lines = []
        for i in range(60):
            for tid in ("T1", "T2", "ORCH"):
                kind = "renamed" if (tid == "T1" and i == 0) else "continue"
                lines.append(json.dumps({"thread": tid, "decision": kind, "n": i, "at": stamp,
                                         **({"key": "k0"} if kind == "renamed" else {})}))
        store.DECISIONS_LOG.parent.mkdir(parents=True, exist_ok=True)
        store.DECISIONS_LOG.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with store._dec_lock:
            store._load_index()

    def tearDown(self) -> None:
        store.DECISIONS_LOG.unlink(missing_ok=True)
        with store._dec_lock:
            store._load_index()
        super().tearDown()

    def test_done_threads_keep_a_short_index_and_read_the_rest_when_asked(self) -> None:
        self.assertEqual(len(store._index["T1"]), store.DONE_INDEX_KEEP)
        self.assertEqual(len(store._index["T2"]), 60)
        self.assertEqual(len(store._index["ORCH"]), 60)
        got = store.recent_decisions("T1", n=60)
        self.assertEqual([d["n"] for d in got], list(range(60)))
        self.assertEqual(len(store._index["T1"]), 60)
        self.assertEqual([d["n"] for d in store.recent_decisions("T1", n=3)], [57, 58, 59])

    def test_dedup_looks_past_the_short_index(self) -> None:
        self.assertNotIn("renamed", [d["decision"] for d in store._index["T1"]])
        wrote = store.log_decision_once({"thread": "T1", "decision": "renamed"}, "k0")
        self.assertFalse(wrote, "the same decision from the same inputs was logged again")
        self.assertTrue(store.log_decision_once({"thread": "T1", "decision": "renamed"}, "k1"))


class BigBoardLatencyTests(_StoreCase):
    """2,000 threads, 15,000 messages, 10,000 permissions: what a click and a page open cost under store.lock."""

    def test_one_thread_save_page_open_and_writer_snapshot_stay_fast(self) -> None:
        self.use(_board(2000, 15000, 10000, active=200))
        slow = _cpu_slowdown()
        with store.lock:
            q = payload.feed.subscribe(store.state)
        tid = "T1999"

        def best(fn: Any, n: int = 5) -> float:
            out = float("inf")
            for _ in range(n):
                t0 = time.perf_counter()
                fn()
                out = min(out, (time.perf_counter() - t0) * 1000)
                while not q.empty():
                    q.get_nowait()
            return out

        def click() -> None:
            with store.lock:
                store.state["threads"][tid]["pinned"] = store.now() + str(time.perf_counter())
            store.save_and_push(tids=(tid,))

        def page_open() -> None:
            with store.lock:
                payload.feed.unsubscribe(payload.feed.subscribe(store.state))

        committed = [store._snapshot(store.state, {})]

        def writer_snapshot(hint: frozenset[str] | None) -> None:
            with store.lock:
                store.state["threads"][tid]["updated"] = store.now() + str(time.perf_counter())
                store.state["messages"].append({"id": f"x{time.perf_counter()}", "thread": tid,
                                                "state": "queued", "principal": "user"})
                committed[0] = store._snapshot(store.state, committed[0], hint)

        click_ms = best(click)
        open_ms = best(page_open)
        hinted_ms = best(lambda: writer_snapshot(frozenset({tid})))
        full_ms = best(lambda: writer_snapshot(None), n=3)
        full_push_ms = best(lambda: store.save_and_push(), n=3)
        report = (f"click {click_ms:.1f} ms, page open {open_ms:.1f} ms, hinted snapshot {hinted_ms:.1f} ms, "
                  f"full snapshot {full_ms:.1f} ms, full push {full_push_ms:.1f} ms (cpu x{slow:.1f})")
        print(report)
        self.assertLess(click_ms, 50.0 * slow, report)
        self.assertLess(open_ms, 30.0 * slow, report)
        self.assertLess(hinted_ms, 60.0 * slow, report)
        self.assertLess(click_ms, full_push_ms, report)
        self.assertLess(hinted_ms, full_ms, report)


if __name__ == "__main__":
    unittest.main()

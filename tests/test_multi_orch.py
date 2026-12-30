"""Unit and real-HTTP API tests for Multi-Orchestrator (1..N ORCHs: base + scoped batch orchestrators)."""
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-multi-orch-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, events, multi_orch, store, threads, web

assert config.DATA == TMP, "tests must never touch the real data folder"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)


class TestMultiOrch(unittest.TestCase):
    def setUp(self):
        with store.lock:
            store.state["messages"], store.state["threads"], store.state["permissions"] = [], {}, []
            store.state["orchestrators"] = {}
            store.state["orchEvents"] = {"pending": [], "sent": []}
            store.procs.clear()
        threads.ensure_orch()
        multi_orch.ensure_base()
        with store.lock:
            for i in range(1, 13):
                tid = f"T{i:02d}"
                store.state["threads"][tid] = {
                    "id": tid,
                    "title": f"Batch item {i}",
                    "status": "working",
                    "run": "idle",
                    "needs": "",
                    "options": [],
                }

    def test_base_orchestrator_always_present_and_cannot_retire(self):
        orchs = multi_orch.list_orchestrators()
        self.assertEqual(len(orchs), 1)
        self.assertEqual(orchs[0]["orch_id"], "base")
        self.assertEqual(orchs[0]["role"], "base")
        self.assertEqual(orchs[0]["status"], "active")
        self.assertEqual(orchs[0]["progress"]["total"], 12)

        with self.assertRaises(ValueError):
            multi_orch.retire("base")
        with self.assertRaises(ValueError):
            multi_orch.drain("base")

    def test_spawn_batch_of_ten_routes_exclusively_to_scoped_orch_and_auto_retires(self):
        batch_tids = [f"T{i:02d}" for i in range(1, 11)]  # 10 threads
        code, out = _post("/api/orchestrators/spawn", {
            "scope_thread_ids": batch_tids,
            "summary": "Auth refactor batch (10 threads)",
            "scope_repos": ["osnova-gmbh/board"],
        })
        self.assertEqual(code, 200, out)
        orch = out["orchestrator"]
        oid = orch["orch_id"]
        self.assertEqual(orch["role"], "batch")
        self.assertEqual(orch["status"], "active")
        self.assertEqual(orch["scope_thread_ids"], batch_tids)
        self.assertEqual(orch["progress"], {"total": 10, "finished": 0, "active": 10})

        # Owner routing: T01..T10 -> scoped oid; T11, T12 -> base.
        self.assertEqual(multi_orch.owner_of("T01"), oid)
        self.assertEqual(multi_orch.owner_of("T10"), oid)
        self.assertEqual(multi_orch.owner_of("T11"), "base")
        self.assertEqual(multi_orch.owner_of("T12"), "base")

        # Event for T03 (scoped) goes ONLY to scoped orchestrator, never Base ORCH!
        r1 = multi_orch.route_decision("T03", "complete", "T03 finished its tests")
        self.assertEqual(r1["orch_id"], oid)
        self.assertTrue(r1["routed"])
        # Also verify events.record_event respects scope isolation automatically!
        self.assertTrue(events.record_event("T04", "ask-user", "T04 needs batch review"))
        with store.lock:
            base_pending = list(store.state["orchEvents"]["pending"])
        self.assertEqual([e["thread"] for e in base_pending], ["T03", "T04"], "Base ORCH's consumer still hears scoped events")
        snap = multi_orch.orch_snapshot(oid)
        self.assertEqual([e["thread"] for e in snap["pending_events"]], ["T03", "T04"])

        # Event for T11 (unscoped) routes cleanly to Base ORCH.
        r_base = multi_orch.route_decision("T11", "complete", "T11 finished")
        self.assertEqual(r_base["orch_id"], "base")
        with store.lock:
            base_pending_after = [e["thread"] for e in store.state["orchEvents"]["pending"]]
        self.assertEqual(base_pending_after, ["T03", "T04", "T11"])

        # Conflict check: spawning another scoped orch claiming T05 fails with 409.
        code_conf, conf_out = _post("/api/orchestrators/spawn", {"scope_thread_ids": ["T05", "T11"]})
        self.assertEqual(code_conf, 409, conf_out)
        self.assertIn("T05", conf_out["conflicts"])

        # Finish 9 of 10 threads -> still active, not yet retired.
        with store.lock:
            for tid in batch_tids[:9]:
                store.state["threads"][tid]["status"] = "done"
        self.assertEqual(multi_orch.auto_retire_completed(), [])
        cur = multi_orch.get_orchestrator(oid)
        assert cur is not None
        self.assertEqual(cur["status"], "active")
        self.assertEqual(cur["progress"], {"total": 10, "finished": 9, "active": 1})

        # Finish the 10th thread (complete=True counts as finished) -> watch() auto-retires!
        with store.lock:
            store.state["threads"][batch_tids[9]]["complete"] = True
        retired = multi_orch.watch()
        self.assertEqual(retired, [oid])
        final = multi_orch.get_orchestrator(oid)
        assert final is not None
        self.assertEqual(final["status"], "retired")
        self.assertIsNotNone(final["retired_at"])
        # Base orchestrator remains active and untouched.
        base = multi_orch.get_orchestrator("base")
        assert base is not None
        self.assertEqual(base["status"], "active")
        # Once retired, thread ownership returns to base.
        self.assertEqual(multi_orch.owner_of("T01"), "base")

    def _spawn(self, ids):
        return multi_orch.spawn_scoped(ids, summary="batch")["orch_id"]

    def test_unknown_event_kind_is_not_routed_to_a_scoped_inbox(self):
        oid = self._spawn(["T01", "T02"])
        self.assertIsNone(multi_orch.route_event_if_scoped("T01", "not-a-kind", "x", "normal"))
        self.assertFalse(multi_orch.route_decision("T01", "not-a-kind", "x")["routed"])
        self.assertEqual(multi_orch.orch_snapshot(oid)["pending_events"], [])

    def test_probe_event_resolves_to_its_scoped_parent(self):
        oid = self._spawn(["T01", "T02"])
        with store.lock:
            store.state["threads"]["P01"] = {"id": "P01", "kind": "probe", "spawned_by": "T01", "status": "working"}
        self.assertEqual(multi_orch.route_decision("P01", "complete", "found it")["orch_id"], oid)
        ev = multi_orch.orch_snapshot(oid)["pending_events"]
        self.assertEqual([e["thread"] for e in ev], ["T01"])
        self.assertTrue(ev[0]["line"].startswith("probe P01:"))

    def test_retire_hands_every_unread_scoped_event_back_to_base(self):
        oid = self._spawn(["T01", "T02"])
        with store.lock:        # an event that only reached the scoped inbox, never Base ORCH's box
            multi_orch._registry()[oid]["pending_events"].append(
                {"thread": "T02", "title": "", "decision": "ask-user", "line": "T02 waits", "at": 1.0, "level": "normal"})
        events.record_event("T01", "complete", "T01 done")
        multi_orch.retire(oid, reason="done")
        with store.lock:
            base = [(e["thread"], e["decision"]) for e in store.state["orchEvents"]["pending"]]
            left = multi_orch._registry()[oid]["pending_events"]
        self.assertEqual(sorted(base), [("T01", "complete"), ("T02", "ask-user")])
        self.assertEqual(left, [])
        multi_orch.retire(oid)       # idempotent: no duplicates
        with store.lock:
            self.assertEqual(len(store.state["orchEvents"]["pending"]), 2)

    def test_http_orchestrators_list_retire_and_auth(self):
        # Work-thread agent T01 cannot spawn a scoped orchestrator -> 403.
        code_agent, _ = _post("/api/orchestrators/spawn", {"scope_thread_ids": ["T01"]}, agent="T01", cookie=False)
        self.assertEqual(code_agent, 403)

        # ORCH agent CAN spawn a scoped orchestrator -> 200.
        code_orch, out_orch = _post(
            "/api/orchestrators/spawn",
            {"scope_thread_ids": ["T01", "T02"], "summary": "ORCH-spawned batch"},
            agent="ORCH",
            cookie=False,
        )
        self.assertEqual(code_orch, 200, out_orch)
        oid = out_orch["orchestrator"]["orch_id"]

        # GET /api/orchestrators returns base + active scoped.
        code_get, list_data, _ = _post.request("/api/orchestrators")
        self.assertEqual(code_get, 200, list_data)
        self.assertEqual(list_data["base_id"], "base")
        self.assertEqual(list_data["active_count"], 2)
        self.assertEqual([o["orch_id"] for o in list_data["orchestrators"]], ["base", oid])

        # Retiring base via API -> 400.
        code_base, _ = _post("/api/orchestrators/base/retire", {"reason": "no"})
        self.assertEqual(code_base, 400)

        # Retiring scoped orchestrator via API -> 200.
        code_ret, ret_out = _post(f"/api/orchestrators/{oid}/retire", {"reason": "operator cancelled batch"})
        self.assertEqual(code_ret, 200, ret_out)
        self.assertEqual(ret_out["orchestrator"]["status"], "retired")

        # GET /api/orchestrators?include_retired=0 omits retired.
        code_filt, filt_data, _ = _post.request("/api/orchestrators?include_retired=0")
        self.assertEqual(code_filt, 200)
        self.assertEqual([o["orch_id"] for o in filt_data["orchestrators"]], ["base"])


if __name__ == "__main__":
    unittest.main()

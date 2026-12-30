"""Unit and real-HTTP API tests for Native `Super` Executive Supervisor Agent v1 (board/super_agent.py)."""
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-super-agent-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, db, fleet, multi_orch, result_cards, store, super_agent, threads, web

assert config.DATA == TMP, "tests must never touch the real data folder"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)


class TestSuperAgent(unittest.TestCase):
    def setUp(self):
        with store.lock:
            store.state["messages"], store.state["threads"], store.state["permissions"] = [], {}, []
            store.state["orchestrators"] = {}
            store.state["orchEvents"] = {"pending": [], "sent": []}
            store.state["superAgent"] = {}
            store.state["quota"] = {}
            store.procs.clear()
        threads.ensure_orch()
        multi_orch.ensure_base()
        repo = store.board_store()
        assert isinstance(repo, db.SqliteBoardStore)
        with sqlite3.connect(repo.path) as con:
            con.execute("DELETE FROM result_cards")
            con.execute("DELETE FROM fleet_machines")
            con.commit()
        with store.lock:
            store.state["threads"]["T01"] = {
                "id": "T01", "title": "Done batch task A", "status": "done", "run": "idle", "needs": "", "options": [],
            }
            store.state["threads"]["T02"] = {
                "id": "T02", "title": "Done batch task B", "status": "done", "run": "idle", "needs": "", "options": [],
            }
            store.state["threads"]["T03"] = {
                "id": "T03", "title": "Prod deploy waiting", "status": "need", "run": "idle",
                "needs": "Approve production deploy?", "options": [{"label": "Approve", "text": "Approve"}],
            }

    def test_shadow_mode_default_logs_counterfactuals_filters_noise_and_does_not_mutate(self):
        self.assertEqual(super_agent.get_mode(), "shadow")

        # 1. Spawn a scoped orchestrator whose threads (T01, T02) are already done -> Tier 0 retire candidate.
        scoped = multi_orch.spawn_scoped(["T01", "T02"], summary="Finished batch")
        oid = scoped["orch_id"]

        # 2. Record an open turn_result card on closed thread T01 -> Tier 0 auto-close candidate.
        c_done = result_cards.record_turn_card(
            "T01",
            store.state["threads"]["T01"],
            {"id": "m_done", "thread": "T01", "state": "answered", "answer": "All green"},
        )
        # 3. Record an escalation card on T03 -> Tier 2 escalation.
        c_esc = result_cards.record_turn_card(
            "T03",
            store.state["threads"]["T03"],
            {"id": "m_esc", "thread": "T03", "state": "answered", "answer": "Need prod deploy decision"},
        )
        assert c_done is not None and c_esc is not None

        # 4. Add a waiting permission card (Tier 2), an unhealthy fleet node (Tier 2), and ORCH chatter noise.
        with store.lock:
            store.state["permissions"].append({
                "id": "perm_1", "thread": "T03", "state": "waiting", "tool": "Bash", "rule": "prod deploy",
            })
            store.state["orchEvents"]["pending"].append({
                "thread": "T03", "decision": "handoff", "line": "noisy internal handoff", "at": 1.0, "level": "low",
            })
        fleet.Registry(config.STATE_FILE.with_name("board.db")).put(
            "vps-west-1", state="unhealthy", address="192.0.2.5", tailnet_host="vps-west-1",
        )
        store.log_decision({"thread": "ORCH", "decision": "re-ask", "source": "rule", "needs": "chatter"})
        store.log_decision({"thread": "ORCH", "decision": "not-repeated", "source": "rule"})

        # Run POST /api/super/tick in Shadow Mode.
        code, tick1 = _post("/api/super/tick", {})
        self.assertEqual(code, 200, tick1)
        self.assertEqual(tick1["mode"], "shadow")
        self.assertEqual(tick1["executed"], [], "Shadow mode must NOT execute mutations")
        self.assertGreater(tick1["noise_filtered"], 0, "ORCH chatter must be counted as filtered noise")

        # Verify nothing was mutated in Shadow Mode.
        cur_orch = multi_orch.get_orchestrator(oid)
        assert cur_orch is not None
        self.assertEqual(cur_orch["status"], "active", "Shadow mode must not retire orchestrators")
        cur_card = result_cards.get_card(c_done["card_id"])
        assert cur_card is not None
        self.assertEqual(cur_card["status"], "open", "Shadow mode must not settle cards")

        # Verify counterfactuals captured both Tier 0 auto-resolvable and Tier 2 escalations.
        actions = {c["action"]: c for c in tick1["counterfactuals"]}
        self.assertIn("retire_orchestrator", actions)
        self.assertTrue(actions["retire_orchestrator"]["would_execute"])
        self.assertEqual(actions["retire_orchestrator"]["tier"], 0)
        self.assertIn("settle_closed_thread_card", actions)
        self.assertIn("escalate_permission", actions)
        self.assertFalse(actions["escalate_permission"]["would_execute"])
        self.assertEqual(actions["escalate_permission"]["tier"], 2)
        self.assertIn("escalate_fleet_unhealthy", actions)
        self.assertIn("escalate_result_card", actions)

        # Second identical tick must NOT emit duplicate digest/escalation noise into feed!
        code2, tick2 = _post("/api/super/tick", {})
        self.assertEqual(code2, 200)
        self.assertEqual(tick2["emitted"], [], "Unchanged state must not spam the calm executive feed")

        # GET /api/super/feed returns calm items + counterfactuals and no raw ORCH chatter items.
        fcode, feed, _ = _post.request("/api/super/feed?include_counterfactuals=1")
        self.assertEqual(fcode, 200, feed)
        self.assertEqual(feed["mode"], "shadow")
        self.assertEqual(feed["tick_count"], 2)
        self.assertTrue(any(item["kind"] == "digest" for item in feed["feed"]))
        self.assertTrue(any(item["kind"] == "escalation" and item["tier"] == 2 for item in feed["feed"]))
        for item in feed["feed"]:
            self.assertNotIn("re-ask", item["title"].lower())
            self.assertNotIn("not-repeated", item["title"].lower())
        self.assertGreaterEqual(len(feed["counterfactuals"]), 5)

    def test_active_mode_executes_tier0_and_preserves_tier2_escalations(self):
        scoped = multi_orch.spawn_scoped(["T01", "T02"], summary="Ready to retire")
        oid = scoped["orch_id"]
        c_done = result_cards.record_turn_card(
            "T01",
            store.state["threads"]["T01"],
            {"id": "m_done_act", "thread": "T01", "state": "answered", "answer": "Complete"},
        )
        c_esc = result_cards.record_turn_card(
            "T03",
            store.state["threads"]["T03"],
            {"id": "m_esc_act", "thread": "T03", "state": "answered", "answer": "Needs human approval"},
        )
        assert c_done is not None and c_esc is not None

        # Switch to active mode via POST /api/super/mode.
        mcode, mout = _post("/api/super/mode", {"mode": "active"})
        self.assertEqual(mcode, 200, mout)
        self.assertEqual(mout["mode"], "active")
        self.assertTrue(mout["changed"])

        # Tick executes Tier 0 actions (retire scoped orch + settle closed thread card), keeps Tier 2 open.
        tcode, tout = _post("/api/super/tick", {})
        self.assertEqual(tcode, 200, tout)
        self.assertEqual(tout["mode"], "active")
        executed_actions = {e["action"] for e in tout["executed"]}
        self.assertIn("retire_orchestrator", executed_actions)
        self.assertIn("settle_closed_thread_card", executed_actions)

        orch_after = multi_orch.get_orchestrator(oid)
        assert orch_after is not None
        self.assertEqual(orch_after["status"], "retired")

        done_card_after = result_cards.get_card(c_done["card_id"])
        assert done_card_after is not None
        self.assertEqual(done_card_after["status"], "settled")
        self.assertEqual(done_card_after["settlement"]["actor"], "super")

        esc_card_after = result_cards.get_card(c_esc["card_id"])
        assert esc_card_after is not None
        self.assertEqual(esc_card_after["status"], "open", "Tier 2 escalation cards must remain open for human")

    def test_super_api_validation_and_agent_auth_guards(self):
        # Invalid mode -> 400.
        code_bad, _ = _post("/api/super/mode", {"mode": "autonomous"})
        self.assertEqual(code_bad, 400)

        # Work-thread agent refused on /api/super/mode, /api/super/tick, and /api/super/feed.
        c1, _ = _post("/api/super/mode", {"mode": "active"}, agent="T03", cookie=False)
        c2, _ = _post("/api/super/tick", {}, agent="T03", cookie=False)
        c3, _, _ = _post.request("/api/super/feed", agent="T03", cookie=False)
        self.assertEqual(c1, 403)
        self.assertEqual(c2, 403)
        self.assertEqual(c3, 401)


if __name__ == "__main__":
    unittest.main()

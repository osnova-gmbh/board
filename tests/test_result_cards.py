"""Unit, SQLite migration, and real-HTTP API tests for persisted per-turn Result Cards (board/result_cards.py)."""
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-result-cards-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, db, decisions, result_cards, status, store, super_agent, threads, web

assert config.DATA == TMP, "tests must never touch the real data folder"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

_post = real_post.poster(web)


class TestResultCards(unittest.TestCase):
    def setUp(self):
        with store.lock:
            store.state["messages"], store.state["threads"], store.state["permissions"] = [], {}, []
            store.procs.clear()
        threads.ensure_orch()
        # Clear result_cards table between test cases.
        repo = store.board_store()
        assert isinstance(repo, db.SqliteBoardStore)
        with sqlite3.connect(repo.path) as con:
            con.execute("DELETE FROM result_cards")
            con.commit()
        with store.lock:
            store.state["threads"]["T01"] = {
                "id": "T01",
                "title": "Implement OAuth login",
                "status": "need",
                "run": "idle",
                "done": "Added OAuth callback and unit tests. https://github.com/osnova-gmbh/board/pull/1550",
                "left": "",
                "needs": "",
                "complete": True,
                "options": [
                    {"label": "Run e2e", "text": "Run playwright e2e", "rec": True},
                    {"label": "Security review", "text": "Independent security review", "review": "security"},
                ],
                "updated": store.now(),
            }
            store.state["threads"]["T02"] = {
                "id": "T02",
                "title": "Deploy staging fix",
                "status": "need",
                "run": "idle",
                "done": "",
                "left": "Awaiting prod DNS approval",
                "needs": "Approve production DNS change?",
                "complete": False,
                "options": [{"label": "Approve", "text": "Approved"}, {"label": "Deny", "text": "Denied"}],
                "updated": store.now(),
            }

    def test_additive_sqlite_migration_on_existing_db_without_breaking_version(self):
        """Opening a legacy DB missing result_cards adds the table cleanly without bumping user_version."""
        db_path = TMP / "legacy_upgrade.db"
        if db_path.exists():
            db_path.unlink()
        s1 = db.SqliteBoardStore(db_path)
        with sqlite3.connect(db_path) as con:
            ver_before = con.execute("PRAGMA user_version").fetchone()[0]
            con.execute("DROP TABLE result_cards")
            con.commit()
        s2 = db.SqliteBoardStore(db_path)
        with sqlite3.connect(db_path) as con:
            ver_after = con.execute("PRAGMA user_version").fetchone()[0]
            exists = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='result_cards'").fetchone()
        self.assertEqual(ver_before, ver_after)
        self.assertIsNotNone(exists)
        self.assertIsInstance(s1, db.SqliteBoardStore)
        self.assertIsInstance(s2, db.SqliteBoardStore)

    def test_record_turn_card_builds_typed_schema_artifacts_keybindings_and_enriches_idempotently(self):
        msg = {
            "id": "m_turn_1",
            "thread": "T01",
            "state": "answered",
            "answer": "Implemented OAuth login.\nPR: https://github.com/osnova-gmbh/board/pull/1550\nGOAL REACHED: yes",
            "answeredAt": "2026-12-30T05:00:00Z",
        }
        card = result_cards.record_turn_card("T01", store.state["threads"]["T01"], msg)
        self.assertIsNotNone(card)
        assert card is not None
        self.assertEqual(card["thread_id"], "T01")
        self.assertEqual(card["turn_id"], "m_turn_1")
        self.assertEqual(card["kind"], "turn_result")
        self.assertEqual(card["status"], "open")
        self.assertTrue(any(a["kind"] == "pr" and "1550" in a["ref"] for a in card["artifacts"]))
        # First action is "accept" since thread.complete=True, followed by thread options, with A/S/D keys.
        self.assertEqual(card["actions"][0]["id"], "accept")
        self.assertEqual([a["key"] for a in card["actions"]], ["A", "S", "D"])

        # Enrich same turn after async summary completes: card_id stays identical, title/summary update.
        enriched_msg = dict(msg, title="OAuth login ready", summary="OAuth callback implemented and PR #1550 opened.")
        enriched = result_cards.record_turn_card("T01", store.state["threads"]["T01"], enriched_msg)
        assert enriched is not None
        self.assertEqual(enriched["card_id"], card["card_id"])
        self.assertEqual(enriched["title"], "OAuth login ready")
        self.assertIn("PR #1550", enriched["summary"])

    def test_summary_redacts_secret_tokens(self):
        secrets = ["ghp_" + "a1B2c3D4e5F6g7H8i9J0", "sk-" + "abcdefghijklmnop1234", "Bearer " + "abcdefgh12345678",
                   "api_key=" + "supersecretvalue99"]
        msg = {"id": "m_sec", "thread": "T01", "state": "answered", "answeredAt": "2026-12-30T05:00:00Z",
               "summary": "pushed with " + " and ".join(secrets)}
        card = result_cards.record_turn_card("T01", store.state["threads"]["T01"], msg)
        assert card is not None
        for sec in secrets:
            self.assertNotIn(sec.split("=")[-1].split(" ")[-1], card["summary"])
        self.assertIn("REDACTED", card["summary"])
        derived = dict(store.state["threads"]["T01"], done="used ghp_" + "Zz9Yy8Xx7Ww6Vv5Uu4Tt3")
        card2 = result_cards.record_turn_card("T01", derived, {"id": "m_sec2", "thread": "T01", "state": "answered"})
        assert card2 is not None
        self.assertNotIn("Zz9Yy8Xx7Ww6Vv5Uu4Tt3", card2["summary"])

    def test_a_settled_card_is_never_rewritten_by_a_later_enrichment(self):
        msg = {"id": "m_imm", "thread": "T01", "state": "answered", "answer": "first", "title": "First title",
               "summary": "First summary", "answeredAt": "2026-12-30T05:00:00Z"}
        card = result_cards.record_turn_card("T01", store.state["threads"]["T01"], msg)
        assert card is not None
        settled = result_cards.settle_card(card["card_id"], action_id="accept", actor="user")
        self.assertEqual(settled["status"], "settled")
        again = result_cards.record_turn_card("T01", dict(store.state["threads"]["T01"], options=[]),
                                              dict(msg, title="Other", summary="Other summary"))
        assert again is not None
        got = result_cards.get_card(card["card_id"])
        assert got is not None
        for key in ("kind", "title", "summary", "artifacts", "actions", "status", "settlement"):
            self.assertEqual(got[key], settled[key], key)
        self.assertEqual(got["title"], "First title")

    def test_a_new_turn_result_supersedes_the_older_open_one_and_never_an_escalation(self):
        t1, t2 = store.state["threads"]["T01"], store.state["threads"]["T02"]
        esc = result_cards.record_turn_card("T02", t2, {"id": "e1", "thread": "T02", "state": "answered", "answer": "approve?"})
        old = result_cards.record_turn_card("T01", t1, {"id": "r1", "thread": "T01", "state": "answered", "answer": "one"})
        new = result_cards.record_turn_card("T01", t1, {"id": "r2", "thread": "T01", "state": "answered", "answer": "two"})
        assert esc is not None and old is not None and new is not None
        self.assertEqual(esc["kind"], "escalation")
        self.assertEqual(result_cards.get_card(old["card_id"])["status"], "superseded")
        self.assertEqual(result_cards.get_card(new["card_id"])["status"], "open")
        self.assertEqual(result_cards.get_card(esc["card_id"])["status"], "open")
        open_ids = {c["card_id"] for c in result_cards.list_cards(status="open")}
        self.assertEqual(open_ids, {esc["card_id"], new["card_id"]})

    def test_action_cap_of_six_and_kind_inference(self):
        many_opts = [{"label": f"Choice {i}", "text": f"Do choice {i}"} for i in range(10)]
        t = dict(store.state["threads"]["T02"], options=many_opts)
        msg = {"id": "m_esc", "thread": "T02", "state": "answered", "answer": "Need prod DNS approval."}
        card = result_cards.record_turn_card("T02", t, msg)
        assert card is not None
        self.assertEqual(card["kind"], "escalation")
        self.assertEqual(len(card["actions"]), 6)
        self.assertEqual([a["key"] for a in card["actions"]], ["A", "S", "D", "Z", "X", "C"])

        fail_msg = {"id": "m_fail", "thread": "T02", "state": "failed", "answer": "Runner exited 1"}
        fail_card = result_cards.record_turn_card("T02", t, fail_msg)
        assert fail_card is not None
        self.assertEqual(fail_card["kind"], "failure")

    def test_http_list_and_settle_cards_and_auth_enforcement(self):
        msg1 = {"id": "m1", "thread": "T01", "state": "answered", "answer": "Turn 1 done", "answeredAt": "2026-12-30T05:00:00Z"}
        msg2 = {"id": "m2", "thread": "T01", "state": "answered", "answer": "Turn 2 done", "answeredAt": "2026-12-30T05:05:00Z"}
        c1 = result_cards.record_turn_card("T01", store.state["threads"]["T01"], msg1)
        c2 = result_cards.record_turn_card("T01", store.state["threads"]["T01"], msg2)
        assert c1 is not None and c2 is not None

        # GET /api/threads/T01/cards returns both newest-first.
        code, data, _ = _post.request("/api/threads/T01/cards")
        self.assertEqual(code, 200, data)
        self.assertEqual(data["thread_id"], "T01")
        self.assertEqual([c["card_id"] for c in data["cards"]], [c2["card_id"], c1["card_id"]])

        # Unknown thread -> 404.
        code_404, _, _ = _post.request("/api/threads/T999/cards")
        self.assertEqual(code_404, 404)

        # Unauthenticated read -> 401.
        code_401, _, _ = _post.request("/api/threads/T01/cards", cookie=False)
        self.assertEqual(code_401, 401)

        # Work-thread agent cannot settle a card -> 403.
        code_agent, _, _ = _post.request(
            f"/api/cards/{c2['card_id']}/settle",
            {"action_id": "accept"},
            agent="T01",
            cookie=False,
        )
        self.assertEqual(code_agent, 403)

        # Missing action_id -> 400.
        code_400, _ = _post(f"/api/cards/{c2['card_id']}/settle", {"note": "missing action"})
        self.assertEqual(code_400, 400)

        # Valid settle -> 200.
        code_ok, settled = _post(
            f"/api/cards/{c2['card_id']}/settle",
            {"action_id": "accept", "note": "Verified green"},
        )
        self.assertEqual(code_ok, 200, settled)
        self.assertTrue(settled["ok"])
        self.assertEqual(settled["card"]["status"], "settled")
        self.assertIsNotNone(settled["card"]["settled_at"])
        self.assertEqual(settled["card"]["settlement"]["action_id"], "accept")
        self.assertEqual(settled["card"]["settlement"]["actor"], "user")
        self.assertEqual(settled["card"]["settlement"]["note"], "Verified green")

        # Double settle -> 409 conflict.
        code_dup, dup_out = _post(f"/api/cards/{c2['card_id']}/settle", {"action_id": "accept"})
        self.assertEqual(code_dup, 409, dup_out)

        # The older turn result was superseded by the newer one; settling the newer leaves nothing open.
        code_open, open_data, _ = _post.request("/api/threads/T01/cards?status=open")
        self.assertEqual(code_open, 200)
        self.assertEqual(open_data["cards"], [])
        code_set, set_data, _ = _post.request("/api/threads/T01/cards?status=settled")
        self.assertEqual(code_set, 200)
        self.assertEqual([c["card_id"] for c in set_data["cards"]], [c2["card_id"]])
        code_sup, sup_data, _ = _post.request("/api/threads/T01/cards?status=superseded")
        self.assertEqual(code_sup, 200)
        self.assertEqual([c["card_id"] for c in sup_data["cards"]], [c1["card_id"]])

        # Unknown card_id -> 404.
        code_missing, _ = _post("/api/cards/card_does_not_exist/settle", {"action_id": "accept"})
        self.assertEqual(code_missing, 404)

    def _finish_turn(self, tid, mid, *, answer="done", summary=None):
        """What runs.py does at a run's end: the thread shows the deciding placeholder, then the card is recorded."""
        msg = {"id": mid, "thread": tid, "state": "answered", "answer": answer, "answeredAt": store.now()}
        if summary:
            msg["summary"] = summary
        with store.lock:
            store.state["messages"].append(msg)
            t = store.state["threads"][tid]
            t.update(deciding=True, status="working", needs=status.DECIDING_NOTE, complete=False)
            t_snap, msg_snap = dict(t), dict(msg)
        return result_cards.record_turn_card(tid, t_snap, msg_snap)

    def test_deciding_placeholder_is_a_turn_result_and_the_decision_settles_the_kind(self):
        with store.lock:
            store.state["threads"]["W1"] = {"id": "W1", "title": "Work", "status": "working", "run": "idle", "options": []}
        for i in range(5):
            card = self._finish_turn("W1", f"w{i}")
            assert card is not None
            self.assertEqual(card["kind"], "turn_result", "the deciding placeholder is no question")
            with store.lock:
                t = store.state["threads"]["W1"]
                t.pop("deciding", None)
                t.update(needs="", complete=True, status="need")
            decisions.refresh_turn_card("W1", {"id": f"w{i}"})
            got = result_cards.get_card(card["card_id"])
            assert got is not None
            self.assertEqual(got["kind"], "turn_result")
            self.assertIn("accept", [a["id"] for a in got["actions"]])
        ask = self._finish_turn("W1", "w_ask")
        assert ask is not None
        with store.lock:
            t = store.state["threads"]["W1"]
            t.pop("deciding", None)
            t.update(needs="Approve the production change?", complete=False, status="need")
        decisions.refresh_turn_card("W1", {"id": "w_ask"})
        got = result_cards.get_card(ask["card_id"])
        assert got is not None
        self.assertEqual(got["kind"], "escalation")
        cards = result_cards.list_cards(thread_id="W1")
        self.assertEqual(sum(c["kind"] == "escalation" for c in cards), 1)
        self.assertEqual(sum(c["kind"] == "turn_result" for c in cards), 5)
        snap = super_agent.aggregate_state()
        self.assertEqual(sum(1 for c in snap["cards"]["escalation_items"] if c["thread_id"] == "W1"), 1)

    def test_a_summary_written_before_the_run_end_card_is_not_reverted_to_fallback_text(self):
        with store.lock:
            store.state["threads"]["W2"] = {"id": "W2", "title": "Work", "status": "working", "run": "idle", "done": "raw done", "options": []}
            live = {"id": "race1", "thread": "W2", "state": "answered", "answer": "raw", "answeredAt": store.now()}
            store.state["messages"].append(live)
            stale = dict(live)                       # the run end's snapshot, taken before the summary writer finished
            live.update(title="Enriched title", summary="Enriched summary")
        first = result_cards.record_turn_card("W2", dict(store.state["threads"]["W2"]), dict(live))
        assert first is not None
        again = result_cards.record_turn_card("W2", dict(store.state["threads"]["W2"]), stale)
        assert again is not None
        got = result_cards.get_card(first["card_id"])
        assert got is not None
        self.assertEqual(got["title"], "Enriched title")
        self.assertEqual(got["summary"], "Enriched summary")

    def test_enriched_summary_is_still_redacted_after_the_live_merge(self):
        with store.lock:
            store.state["threads"]["W3"] = {"id": "W3", "title": "Work", "status": "working", "run": "idle", "options": []}
            live = {"id": "race2", "thread": "W3", "state": "answered", "answer": "x", "answeredAt": store.now(),
                    "summary": "key sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789 leaked"}
            store.state["messages"].append(live)
        card = result_cards.record_turn_card("W3", dict(store.state["threads"]["W3"]), {k: v for k, v in live.items() if k != "summary"})
        assert card is not None
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz0123456789", card["summary"])


if __name__ == "__main__":
    unittest.main()

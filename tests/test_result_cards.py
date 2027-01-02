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

from board import config, db, result_cards, store, threads, web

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

    def test_deciding_placeholder_records_turn_result_and_supersedes_without_false_escalations(self):
        from board import status
        from board.plugins.core.orchestration import supervisor

        with store.lock:
            store.state["threads"]["T03"] = {
                "id": "T03",
                "title": "Routine work thread",
                "status": "working",
                "run": "idle",
                "deciding": True,
                "done": "Completed step 1",
                "left": "",
                "needs": status.DECIDING_NOTE,
                "complete": False,
                "options": [],
                "updated": store.now(),
            }
        t3 = store.state["threads"]["T03"]
        cards = []
        for idx in range(1, 4):
            m = {
                "id": f"m_work_{idx}",
                "thread": "T03",
                "state": "answered",
                "answer": f"DONE: Step {idx} done\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: no",
                "answeredAt": f"2026-12-30T05:0{idx}:00Z",
            }
            c = result_cards.record_turn_card("T03", dict(t3, done=f"Step {idx} done"), m)
            assert c is not None
            cards.append(c)
            self.assertEqual(c["kind"], "turn_result")
            self.assertNotIn(status.DECIDING_NOTE, c["summary"])

        # Older open turn_result cards are superseded; only the newest stays open, with zero false escalations.
        self.assertEqual(result_cards.get_card(cards[0]["card_id"])["status"], "superseded")
        self.assertEqual(result_cards.get_card(cards[1]["card_id"])["status"], "superseded")
        self.assertEqual(result_cards.get_card(cards[2]["card_id"])["status"], "open")
        snap = supervisor.aggregate_state()
        self.assertEqual(snap["cards"]["escalations"], 0)
        self.assertEqual(snap["cards"]["open_total"], 1)

        # Transient deciding/restart placeholders without deciding=True still infer turn_result.
        for placeholder in (status.DECIDING_NOTE, "the orchestrator is deciding this...", "the board restarted while working"):
            c_tr = result_cards.build_from_turn(
                "T03",
                {"id": "T03", "title": "Routine", "needs": placeholder, "complete": False, "deciding": False},
                {"id": "m_tr", "thread": "T03", "state": "answered", "answer": "Done."},
            )
            self.assertEqual(c_tr.kind, "turn_result")
            self.assertNotIn(placeholder, c_tr.summary)

    def test_decision_refresh_upgrades_ask_user_and_keeps_complete_with_accept(self):
        from board import status, textrules
        from board.plugins.core.orchestration import decisions, supervisor

        # 1. Complete decision: initial deciding card is turn_result; after apply_decision("complete"),
        #    it remains turn_result and gains the "accept" action (and Super Tier 0 auto-closes once done).
        with store.lock:
            store.state["threads"]["T10"] = {
                "id": "T10",
                "title": "Finish feature",
                "cwd": str(TMP),
                "driver": "board",
                "status": "working",
                "run": "idle",
                "deciding": True,
                "done": "Implemented feature and tests",
                "left": "",
                "needs": status.DECIDING_NOTE,
                "complete": False,
                "options": [],
                "updated": store.now(),
            }
            msg_done = {
                "id": "m_done_1",
                "thread": "T10",
                "text": "Implement feature",
                "state": "answered",
                "answer": "Implemented feature and tests.\nDONE: Implemented feature and tests\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes",
                "at": "2026-12-30T05:00:00Z",
                "answeredAt": "2026-12-30T05:01:00Z",
            }
            store.state["messages"].append(msg_done)
        t10 = store.state["threads"]["T10"]
        summ_done = textrules.parse_summary(msg_done["answer"])
        initial_done = result_cards.record_turn_card("T10", dict(t10), dict(msg_done), summ_done)
        assert initial_done is not None
        self.assertEqual(initial_done["kind"], "turn_result")
        self.assertFalse(any(a["id"] == "accept" for a in initial_done["actions"]))

        kind_done = decisions.apply_decision(
            "T10",
            t10,
            msg_done,
            summ_done,
            {"decision": "complete", "reason": "All requested work and tests are finished.", "options": [], "notify": []},
            store.now(),
        )
        self.assertEqual(kind_done, "complete")
        refreshed_done = result_cards.get_card(initial_done["card_id"])
        assert refreshed_done is not None
        self.assertEqual(refreshed_done["kind"], "turn_result")
        self.assertEqual(refreshed_done["actions"][0]["id"], "accept")
        self.assertEqual(refreshed_done["actions"][0]["key"], "A")

        # Closing T10 lets Super Tier 0 auto-settle the turn_result card cleanly.
        with store.lock:
            t10["status"] = "done"
            t10["complete"] = False
            t10["needs"] = ""
        supervisor.set_mode("active")
        tick_out = supervisor.tick()
        self.assertTrue(any(e["action"] == "settle_closed_thread_card" for e in tick_out["executed"]))
        self.assertEqual(result_cards.get_card(initial_done["card_id"])["status"], "settled")

        # 2. Ask-user decision: initial deciding card is turn_result; after apply_decision("ask-user"),
        #    the same card upgrades in place to kind="escalation".
        with store.lock:
            store.state["threads"]["T11"] = {
                "id": "T11",
                "title": "Prod rollout",
                "cwd": str(TMP),
                "driver": "board",
                "status": "working",
                "run": "idle",
                "deciding": True,
                "done": "Prepared production migration",
                "left": "Run migration on production",
                "needs": status.DECIDING_NOTE,
                "asked": "Approve production migration?",
                "complete": False,
                "options": [],
                "updated": store.now(),
            }
            msg_ask = {
                "id": "m_ask_1",
                "thread": "T11",
                "text": "Prepare production migration",
                "state": "answered",
                "answer": "Migration script ready.\nDONE: Prepared production migration\nLEFT: Run migration on production\nNEEDS YOU: Approve production migration?\nGOAL REACHED: no",
                "at": "2026-12-30T05:02:00Z",
                "answeredAt": "2026-12-30T05:03:00Z",
            }
            store.state["messages"].append(msg_ask)
        t11 = store.state["threads"]["T11"]
        summ_ask = textrules.parse_summary(msg_ask["answer"])
        initial_ask = result_cards.record_turn_card("T11", dict(t11), dict(msg_ask), summ_ask)
        assert initial_ask is not None
        self.assertEqual(initial_ask["kind"], "turn_result")

        kind_ask = decisions.apply_decision(
            "T11",
            t11,
            msg_ask,
            summ_ask,
            {
                "decision": "ask-user",
                "reason": "Production migration requires human approval.",
                "classes": "production",
                "ask_user": "Approve running the production database migration?",
                "options": [
                    {"label": "Approve migration", "text": "Approved: run the production migration."},
                    {"label": "Hold off", "text": "Hold off on production migration for now."},
                ],
                "notify": [],
            },
            store.now(),
        )
        self.assertEqual(kind_ask, "ask-user")
        refreshed_ask = result_cards.get_card(initial_ask["card_id"])
        assert refreshed_ask is not None
        self.assertEqual(refreshed_ask["card_id"], initial_ask["card_id"])
        self.assertEqual(refreshed_ask["kind"], "escalation")
        self.assertEqual(refreshed_ask["actions"][0]["label"], "Approve migration")
        self.assertEqual(supervisor.aggregate_state()["cards"]["escalations"], 1)

    def test_async_summary_race_preserves_enriched_title_and_summary(self):
        from board import status

        # Case A: live message in store.state["messages"] was enriched before stale runs.py snapshot records.
        with store.lock:
            msg_live = {
                "id": "m_race_a",
                "thread": "T01",
                "state": "answered",
                "answer": "Raw verbose agent output with details.",
                "answeredAt": "2026-12-30T05:10:00Z",
            }
            store.state["messages"].append(msg_live)
        stale_snap = dict(msg_live)
        with store.lock:
            msg_live["title"] = "Clean OAuth Summary"
            msg_live["subtitle"] = "PR ready"
            msg_live["summary"] = "Concise enriched summary from summary worker."
        enriched = result_cards.record_turn_card("T01", dict(store.state["threads"]["T01"]), dict(msg_live))
        assert enriched is not None
        self.assertEqual(enriched["title"], "Clean OAuth Summary")
        self.assertEqual(enriched["summary"], "Concise enriched summary from summary worker.")

        # Stale unsummarized snapshot arrives afterwards: must NOT clobber enriched title or summary.
        raced = result_cards.record_turn_card(
            "T01",
            dict(store.state["threads"]["T01"], deciding=True, needs=status.DECIDING_NOTE, complete=False),
            stale_snap,
            {"done": "Fallback done text", "left": "", "needs": ""},
        )
        assert raced is not None
        self.assertEqual(raced["card_id"], enriched["card_id"])
        self.assertEqual(raced["title"], "Clean OAuth Summary")
        self.assertEqual(raced["summary"], "Concise enriched summary from summary worker.")

        # Case B: SQLite-level race where stale unsummarized msg is not even in store.state["messages"],
        # while thread kind/actions still update cleanly.
        enriched_b = result_cards.record_turn_card(
            "T02",
            dict(store.state["threads"]["T02"], deciding=True, needs=status.DECIDING_NOTE),
            {
                "id": "m_race_b",
                "thread": "T02",
                "state": "answered",
                "answer": "Raw output",
                "title": "Enriched DNS Title",
                "summary": "Enriched DNS summary text.",
                "answeredAt": "2026-12-30T05:11:00Z",
            },
        )
        assert enriched_b is not None
        self.assertEqual(enriched_b["kind"], "turn_result")

        # Detached unsummarized snapshot upgrades kind -> escalation but preserves enriched title & summary.
        upgraded_b = result_cards.record_turn_card(
            "T02",
            dict(store.state["threads"]["T02"], deciding=False, needs="Approve production DNS change?", complete=False),
            {
                "id": "m_race_b",
                "thread": "T02",
                "state": "answered",
                "answer": "Raw output fallback that must not overwrite summary",
                "answeredAt": "2026-12-30T05:11:00Z",
            },
        )
        assert upgraded_b is not None
        self.assertEqual(upgraded_b["card_id"], enriched_b["card_id"])
        self.assertEqual(upgraded_b["kind"], "escalation")
        self.assertEqual(upgraded_b["title"], "Enriched DNS Title")
        self.assertEqual(upgraded_b["summary"], "Enriched DNS summary text.")

        # A newer genuinely enriched summary still updates an open card, while settled cards stay immutable.
        refined_b = result_cards.record_turn_card(
            "T02",
            dict(store.state["threads"]["T02"]),
            {
                "id": "m_race_b",
                "thread": "T02",
                "state": "answered",
                "title": "Refined DNS Title",
                "summary": "Refined DNS summary.",
                "answeredAt": "2026-12-30T05:11:00Z",
            },
        )
        assert refined_b is not None
        self.assertEqual(refined_b["title"], "Refined DNS Title")
        self.assertEqual(refined_b["summary"], "Refined DNS summary.")

        result_cards.settle_card(refined_b["card_id"], action_id="approve", actor="user")
        after_settle = result_cards.record_turn_card(
            "T02",
            dict(store.state["threads"]["T02"]),
            {"id": "m_race_b", "thread": "T02", "state": "answered", "title": "Mutated", "summary": "Mutated"},
        )
        assert after_settle is not None
        self.assertEqual(after_settle["title"], "Refined DNS Title")
        self.assertEqual(after_settle["summary"], "Refined DNS summary.")

    def test_redact_strips_url_userinfo_credentials_and_preserves_normal_urls(self):
        cases = [
            ("https://user:pw@host/path", "https://[REDACTED]@host/path", "pw"),
            ("http://alice:s3cr3t@example.com:8080/api?x=1", "http://[REDACTED]@example.com:8080/api?x=1", "s3cr3t"),
            ("postgres://dbuser:superpass@192.0.2.10:5432/app", "postgres://[REDACTED]@192.0.2.10:5432/app", "superpass"),
            ("redis://:onlypass@cache.example.com:6379/0", "redis://[REDACTED]@cache.example.com:6379/0", "onlypass"),
            ("https://user:p@ss@api.example.com/v1", "https://[REDACTED]@api.example.com/v1", "p@ss"),
        ]
        for raw, expected, secret in cases:
            redacted = result_cards._redact(f"Connected to {raw} ok")
            self.assertEqual(redacted, f"Connected to {expected} ok")
            self.assertNotIn(secret, redacted)

        # Safe URLs and plain email addresses must remain intact.
        safe_text = (
            "Opened https://github.com/osnova-gmbh/board/pull/1550 and checked "
            "https://example.com:8080/users/bob@example.com (notify alice@example.com)."
        )
        self.assertEqual(result_cards._redact(safe_text), safe_text)

        # Redaction applies to both persisted card title and summary.
        card = result_cards.record_turn_card(
            "T01",
            store.state["threads"]["T01"],
            {
                "id": "m_url_cred",
                "thread": "T01",
                "state": "answered",
                "title": "Pushed to https://bot:topsecret@example.com/repo",
                "summary": "Mirrored https://user:pw12345@registry.example.com/img and https://github.com/osnova-gmbh/board/pull/1550",
                "answeredAt": "2026-12-30T05:12:00Z",
            },
        )
        assert card is not None
        self.assertNotIn("topsecret", card["title"])
        self.assertIn("https://[REDACTED]@example.com/repo", card["title"])
        self.assertNotIn("pw12345", card["summary"])
        self.assertIn("https://[REDACTED]@registry.example.com/img", card["summary"])
        self.assertIn("https://github.com/osnova-gmbh/board/pull/1550", card["summary"])


if __name__ == "__main__":
    unittest.main()

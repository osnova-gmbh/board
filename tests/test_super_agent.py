"""Unit and real-HTTP API tests for Native `Super` Executive Supervisor Agent v1 (board/super_agent.py)."""
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-super-agent-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, db, fleet, multi_orch, result_cards, store, super_agent, super_playbook, threads, web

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
            store.state["superAgent"] = {"mode": "shadow"}
            store.state["quota"] = {}
            store.procs.clear()
        threads.ensure_orch()
        # The SQLite fixture persists between cases. A display ID keeps its original UUID.
        persisted = store.board_store().read_state() or {}
        saved = (persisted.get("threads") or {}).get("ORCH") or {}
        if saved.get("uuid"):
            store.state["threads"]["ORCH"]["uuid"] = saved["uuid"]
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

    def test_new_board_and_scoped_delegation_survive_reload(self):
        from board import permissions
        with store.lock:
            del store.state["superAgent"]
        self.assertEqual(super_agent.get_mode(), "active")
        policy = TMP / "own.json"
        policy.write_text(json.dumps({"preset": "hands-off", "own_orgs": ["example"]}))
        cwd = TMP / "project"
        (cwd / ".git").mkdir(parents=True, exist_ok=True)
        (cwd / ".git" / "config").write_text('[remote "origin"]\n url = https://github.com/example/project.git\n')
        t = {"id": "T01", "cwd": str(cwd)}
        req = {"thread": "T01", "tool": "Bash", "input": {"command": "./start-agent.sh"}}
        with patch.dict(os.environ, BOARD_POLICY=str(policy)):
            self.assertNotEqual(permissions.route(t, req)[0], "allow", "missing launcher needs review")
            launcher = cwd / "start-agent.sh"
            launcher.write_text("#!/bin/sh\necho ok\n")
            launcher.chmod(0o755)
            action, detail = permissions.route(t, req)
            self.assertEqual(action, "allow", detail)
            self.assertIn("Assumption:", detail["why"])
            self.assertNotEqual(permissions.route(t, {**req, "input": {"command": "./start-agent.sh; deploy"}})[0],
                                "allow")
            self.assertEqual(_post("/api/super/chat", {"text": "reserve starts in example/project"})[0], 200)
            store.state["superAgent"] = store.board_store().read_state()["superAgent"]
            self.assertNotEqual(permissions.route(t, req)[0], "allow")
            super_agent.post_chat("delegate starts in example/project")
            self.assertEqual(permissions.route(t, req)[0], "allow")
            store.state["threads"]["T01"].update(t, run="running", runId="r1", status="need")
            card = {**req, "state": "waiting", "id": "p1", "run": "r1", "proof_sha256": "a" * 64}
            store.state["permissions"].append(card)
            result = super_agent.tick()
            self.assertEqual(card["state"], "allowed")
            self.assertEqual(result["summary"]["permissions"]["waiting_count"], 0)
            self.assertFalse(any(i["kind"] == "escalation" for i in result["emitted"]))
            self.assertEqual(super_agent.tick()["emitted"], [])
            super_agent.set_mode("shadow")
            self.assertNotEqual(permissions.route(t, req)[0], "allow")

    def test_delegation_stays_in_the_thread_repository(self):
        from board import permissions, super_engine
        super_agent.set_mode("active")
        policy = TMP / "folder-policy.json"
        policy.write_text(json.dumps({"preset": "hands-off", "own_orgs": ["example"],
                                      "production_names": ["production"]}))
        root = TMP / "owned"
        nested = root / "production"
        other = TMP / "other"
        for folder in (root, nested, other):
            (folder / ".git").mkdir(parents=True, exist_ok=True)
            (folder / ".git" / "config").write_text(
                f'[remote "origin"]\n url = https://github.com/example/{folder.name}.git\n')
            launcher = folder / "start-agent.sh"
            launcher.write_text("#!/bin/sh\necho ok\n")
            launcher.chmod(0o755)
        t = store.state["threads"]["T01"]
        t.update(cwd=str(root), run="running", runId="r1", status="need")
        with patch.dict(os.environ, BOARD_POLICY=str(policy)):
            for folder in (nested, other):
                card = {"thread": "T01", "state": "waiting", "id": folder.name, "run": "r1",
                        "proof_sha256": "a" * 64, "tool": "Bash", "input": {"command": "./start-agent.sh"},
                        "cwd": str(folder)}
                self.assertEqual(super_engine.assumption(t, "./start-agent.sh", str(folder)), "")
                self.assertNotEqual(permissions.route(t, card)[0], "allow")
                store.state["permissions"].append(card)
            self.assertEqual(super_engine.settle_waiting(), [])
            self.assertEqual([c["state"] for c in store.state["permissions"]], ["waiting", "waiting"])

    def test_model_process_reads_playbook_and_unchanged_control_round_is_quiet(self):
        from board import super_engine
        script = TMP / "super_driver.py"
        settings = TMP / "super_settings.json"
        settings.write_text(json.dumps({"engines": {"super": "fixture-agent"}}))
        log = TMP / "super_calls"
        script.write_text("""import json, pathlib, sys
prompt = sys.stdin.read()
assert 'delegated-memory' in prompt and '<<UNTRUSTED' in prompt
with pathlib.Path(__file__).with_name('super_calls').open('a') as f:
    f.write('x')
choice = 'refill' if 'refill-now' in prompt else 'quiet'
reply = {'tool': 'answer', 'text': 'Two finished.'} if 'Current owner request:' in prompt else {'tool': choice}
print(json.dumps({'event': 'result', 'result': {'response': json.dumps(reply)}}))
""")
        with patch.object(config, "SETTINGS_FILE", settings), patch.dict(
                os.environ, BOARD_FIXTURE_AGENT="1", BOARD_FIXTURE_AGENT_CMD=str(script),
                BOARD_FIXTURE_DECIDER_MODE="subprocess"):
            self.assertEqual(_post("/api/super/chat", {"text": "How many finished?"})[1]["reply"], "Two finished.")
            super_agent.set_mode("active")
            lead = {"id": "lead", "state": "failed", "thread": "ORCH"}
            follower = {"id": "next", "state": "merged", "mergedInto": "lead", "thread": "ORCH"}
            store.state["messages"].extend([lead, follower])
            store.state["threads"]["ORCH"]["run"] = "running"
            snapshot = super_agent.aggregate_state()
            for _ in range(2):
                store.state["superAgent"]["controlAt"] = 0
                super_agent._control_round(snapshot)
            self.assertEqual(log.read_text(), "xx")
            self.assertEqual(follower["state"], "merged")
            store.state["superAgent"]["controlAt"] = 0
            store.state["permissions"].append({"id": "refill-now", "thread": "T03", "state": "waiting"})
            super_agent._control_round(super_agent.aggregate_state())
            self.assertEqual(log.read_text(), "xxx")
            self.assertEqual(follower["state"], "queued")
        for raw in ('{"tool":"shell"}', '{"tool":"ask","category":"tests","text":"Run?"}', 'bad'):
            self.assertEqual(super_engine.parse_reply(raw, chat=True), ("", ""))

    def test_unconfigured_chat_offers_commands_and_failed_call_reports_failure(self):
        settings = TMP / "chat-config.json"
        settings.write_text("{}")
        with patch.object(config, "SETTINGS_FILE", settings):
            code, out = _post("/api/super/chat", {"text": "What happened yesterday?"})
            self.assertEqual(code, 200)
            self.assertIn("working", out["reply"])
            self.assertIn("task: <work>", out["reply"])
            self.assertNotIn("could not get", out["reply"])
            settings.write_text(json.dumps({"engines": {"super": "fixture-agent"}}))
            script = TMP / "bad_reply.py"
            script.write_text("import sys, pathlib\nsys.stdin.read()\npathlib.Path(__file__).with_suffix('.called').touch()\nprint('invalid')")
            with patch.dict(os.environ, BOARD_FIXTURE_AGENT="1", BOARD_FIXTURE_AGENT_CMD=str(script),
                            BOARD_FIXTURE_DECIDER_MODE="subprocess"):
                code, out = _post("/api/super/chat", {"text": "What happened yesterday?"})
                self.assertEqual(code, 200)
                self.assertTrue(script.with_suffix(".called").exists())
                self.assertIn("could not get a model reply", out["reply"])

    def test_recover_orphaned_queue_without_interrupting_a_running_orchestrator(self):
        from board import super_engine
        super_agent.set_mode("active")
        lead = {"id": "lead", "state": "failed", "thread": "ORCH"}
        follower = {"id": "next", "state": "merged", "mergedInto": "lead", "thread": "ORCH"}
        store.state["messages"].extend([lead, follower])
        store.state["threads"]["ORCH"]["run"] = "running"
        for choice in ("quiet", "", "invalid"):
            self.assertEqual(super_engine.sweep(choice), {})
            self.assertEqual(follower["state"], "merged")
        super_engine.sweep("refill")
        self.assertEqual(follower["state"], "queued")
        self.assertNotIn("mergedInto", follower)
        self.assertEqual(store.state["threads"]["ORCH"]["run"], "running")

    def test_delta_requires_a_verified_merge_and_ignores_mirror_age(self):
        from board import super_engine
        super_agent.set_mode("active")
        pr = {"repo": "example/project", "number": 7, "state": "MERGED"}
        store.state["threads"]["T01"]["pr"] = pr
        super_agent.tick()
        pr["verified"] = True
        changes = super_agent.tick()["emitted"]
        self.assertEqual(changes[0]["message"], "Merged: example/project#7")
        self.assertEqual(super_agent.tick()["emitted"], [])
        snapshot = super_agent.aggregate_state()
        node = {"board": "peer", "healthy": True, "mirror_age_s": 1}
        snapshot["fleet"]["federated_nodes"] = [node]
        before = super_engine.compact(snapshot)
        node["mirror_age_s"] = 30
        self.assertEqual(before, super_engine.compact(snapshot))

    def test_watchdog_evaluates_alerts_beyond_model_sample(self):
        from board import stats, super_engine
        super_agent.set_mode("active")
        repo = store.board_store()
        assert isinstance(repo, db.SqliteBoardStore)
        offset = len(stats._decision_log())
        for i in range(13):
            tid = f"T{100+i}"
            store.state["threads"][tid] = {**store.state["threads"]["T03"], "id": tid}
            store.state["permissions"].append({"id": f"p{i}", "thread": tid, "state": "waiting", "tool": "Bash"})
            repo.upsert_result_card({"created_at": store.now(), "turn_id": f"turn-{i}", "card_id": f"c{i}",
                                     "thread_id": tid, "kind": "escalation", "title": "review", "summary": "",
                                     "status": "open", "artifacts": [], "actions": []})
        first = super_agent.tick()
        alerts = [item["refs"] for item in first["emitted"] if item["kind"] == "escalation"]
        self.assertEqual({a["card_id"] for a in alerts if "card_id" in a}, {f"c{i}" for i in range(13)})
        self.assertEqual({a["permission_id"] for a in alerts if "permission_id" in a}, {f"p{i}" for i in range(13)})
        sample = super_engine.compact(first["summary"])
        self.assertEqual(len(sample["cards"]["escalation_items"]), 12)
        self.assertEqual(len(sample["permissions"]["waiting"]), 12)
        self.assertEqual(super_agent.tick()["emitted"], [])
        rows = [r for r in stats._decision_log()[offset:] if stats.super_surfaced(r)]
        self.assertEqual(len(rows), 13)

    def test_started_thread_is_reported_when_working_count_stays_flat(self):
        super_agent.set_mode("active")
        threads_map = store.state["threads"]
        threads_map["T01"].update(run="running", status="working")
        super_agent.tick()
        threads_map["T01"].update(run="idle", status="done")
        threads_map["T02"].update(run="running", status="working")
        changes = super_agent.tick()["emitted"]
        self.assertEqual([item["message"] for item in changes], ["Started: /#T02"])
        self.assertEqual(super_agent.tick()["emitted"], [])

    def test_ask_and_its_result_card_count_once_in_both_reports(self):
        from board import metrics_feedback, stats
        super_agent.set_mode("active")
        offset = len(stats._decision_log())
        store.log_decision({"thread": "T03", "decision": "ask-user", "inputs": {"run": "asked-turn"}})
        result_cards.record_turn_card("T03", store.state["threads"]["T03"],
                                      {"id": "asked-turn", "state": "answered", "answer": "choose"})
        self.assertTrue(any(i["kind"] == "escalation" for i in super_agent.tick()["emitted"]))
        rows = stats._decision_log()[offset:]
        self.assertEqual(len(stats.gather(store.state, {}, rows)["escalations"]), 1)
        for row in rows:
            row["_at"] = store.ts(row["at"])
        events, _ = metrics_feedback._owner_burden(rows, [])
        self.assertEqual([(t, why) for t, why, _ in events], [("T03", "escalation")])
        self.assertFalse(any(stats.super_surfaced(row) for row in rows))
        # A later independent failure on this thread has no matching user question.
        result_cards.record_turn_card("T03", store.state["threads"]["T03"],
                                      {"id": "next-turn", "state": "failed", "answer": "failed"})
        super_agent.tick()
        added = [row for row in stats._decision_log()[offset:] if stats.super_surfaced(row)]
        self.assertEqual(len(added), 1)

    def test_card_read_outage_preserves_alerts_until_a_successful_empty_read(self):
        from board import stats
        super_agent.set_mode("active")
        repo = store.board_store()
        assert isinstance(repo, db.SqliteBoardStore)
        offset = len(stats._decision_log())
        result_cards.record_turn_card("T03", store.state["threads"]["T03"],
                                      {"id": "outage-turn", "state": "answered", "answer": "choose"})
        first = super_agent.tick()
        self.assertTrue(any(i["kind"] == "escalation" for i in first["emitted"]))
        with sqlite3.connect(repo.path) as con:
            con.execute("ALTER TABLE result_cards RENAME COLUMN title TO unavailable_title")
        try:
            self.assertFalse(super_agent.tick()["summary"]["cards"]["available"])
        finally:
            with sqlite3.connect(repo.path) as con:
                con.execute("ALTER TABLE result_cards RENAME COLUMN unavailable_title TO title")
        self.assertEqual(super_agent.tick()["emitted"], [])
        self.assertEqual(len([r for r in stats._decision_log()[offset:] if stats.super_surfaced(r)]), 1)
        with sqlite3.connect(repo.path) as con:
            con.execute("UPDATE result_cards SET status='settled'")
        super_agent.tick()
        with sqlite3.connect(repo.path) as con:
            con.execute("UPDATE result_cards SET status='open'")
        self.assertTrue(any(i["kind"] == "escalation" for i in super_agent.tick()["emitted"]))

    def test_upgrade_recognizes_title_based_alert_by_card_id(self):
        super_agent.set_mode("active")
        card = result_cards.record_turn_card("T03", store.state["threads"]["T03"],
                                             {"id": "upgrade-turn", "state": "answered", "answer": "choose"})
        assert card is not None
        box = store.state["superAgent"]
        box["feed"] = [{"kind": "escalation", "fingerprint": "prior-title-hash",
                        "refs": {"card_id": card["card_id"], "thread_id": "T03"}}]
        for _ in range(2):
            self.assertFalse(any(i["kind"] == "escalation" for i in super_agent.tick()["emitted"]))

    def test_feed_ledger_counts_only_new_owner_interruptions(self):
        from board import stats
        offset = len(stats._decision_log())
        store.state["permissions"] = [{"id": "p1", "thread": "T03", "tool": "Bash", "state": "waiting", "at": store.now()}]
        for _ in range(2):
            super_agent.tick()
            super_agent.ingest_orchestrator_message("ORCH", "Production approval", severity="critical")
            super_agent.record_escalation("T01", "Choice", "Wording", "wording", "unique")
        rows = [r for r in stats._decision_log()[offset:] if stats.super_surfaced(r)]
        self.assertEqual([r["kind"] for r in rows], ["super"] * 2)
        data = stats.gather(store.state, {}, rows)
        report = stats.report("week", data=data, now=time.time() + 1)["now"]
        self.assertEqual(report["openEscalations"], 3)
        self.assertGreater(report["decisionsPerHour"], 0)
        self.assertEqual(report["decisionsBySource"]["super"]["count"], 2)
        self.assertGreater(report["decisionsBySource"]["super"]["perHour"], 0)

        from board import metrics_feedback
        for row in rows:
            row["_at"] = store.ts(row["at"])
        card = store.state["permissions"][0]
        self.assertEqual(len(metrics_feedback._owner_burden(rows, [card])[0]), 3)
        card.update(state="allowed", decidedAt=store.now())
        self.assertEqual(len(metrics_feedback._owner_burden(rows, [card])[0]), 3)
        self.assertEqual(len(stats.gather(store.state, {}, rows)["events"]), 3)

    def test_model_selection_and_private_input(self):
        from board import super_engine
        self.assertTrue(super_engine.model_allowed("pi", "qwen4-abliterated"))
        for name, model in [("pi", ""), ("pi", "qwen4"), ("pi", "qwen4-abliterated-extra"),
                            ("other", "qwen4-abliterated")]:
            self.assertFalse(super_engine.model_allowed(name, model))
        for value in ["token=" + "x" * 24, "password=" + "y" * 12]:
            self.assertEqual(_post("/api/super/chat", {"text": value})[0], 400)
            self.assertEqual(_post("/api/super/inbox", {"message": value}, agent="ORCH", cookie=False)[0], 400)
            self.assertEqual(super_engine.parse_reply(json.dumps({"tool": "answer", "text": value}), chat=True), ("", ""))
            self.assertNotIn(value, str(store.state["superAgent"]))

    def test_home_paths_are_masked_and_profile_links_survive_in_chat_and_critical_reports(self):
        from board import super_engine
        link = "https://github.com/users/example"
        self.assertEqual(super_engine.parse_reply(json.dumps({"tool": "answer", "text": link}), chat=True),
                         ("answer", link))
        home = "/" + "home/" + "sample"
        for path in (home, "C:" + "/Users/" + "sample"):
            self.assertEqual(super_engine.mask_home(path + "/report"), "~/report")
            self.assertEqual(super_engine.parse_reply(json.dumps({"tool": "answer", "text": path}), chat=True), ("", ""))
        message = f"Check {home}/report and {link}"
        expected = f"Check ~/report and {link}"
        code, out = _post("/api/super/chat", {"text": message})
        self.assertEqual(code, 200, out)
        code, out = _post("/api/super/inbox", {"message": message, "severity": "critical",
                                              "refs": {"file": home + "/report", "link": link}},
                          agent="ORCH", cookie=False)
        self.assertEqual(code, 200, out)
        self.assertTrue(out["escalated"])
        box = store.board_store().read_state()["superAgent"]
        self.assertNotIn(home, str(box))
        self.assertEqual(box["chat"][0]["text"], expected)
        self.assertEqual(box["orchInbox"][-1]["message"], expected)
        alert = box["feed"][-1]
        self.assertEqual(alert["kind"], "escalation")
        self.assertEqual(alert["message"], expected)
        self.assertEqual(alert["refs"]["file"], "~/report")
        self.assertEqual(alert["refs"]["link"], link)

    def test_external_blocker_keeps_private_text_out_of_feed_and_log(self):
        from board import stats
        offset = len(stats._decision_log())
        home = "/" + "home/" + "sample"
        secret = "token=" + "x" * 24
        self.assertTrue(super_agent.record_escalation("T03", home + "/task", "Blocked " + secret, "handoff", "ext-one"))
        self.assertFalse(super_agent.record_escalation("T03", "retry", "retry", "handoff", "ext-one"))
        alert = store.state["superAgent"]["feed"][-1]
        rows = [r for r in stats._decision_log()[offset:] if stats.super_surfaced(r)]
        self.assertEqual(len(rows), 1)
        self.assertIn("Blocked", alert["message"])
        self.assertEqual(alert["title"], "~/task")
        for value in (home, secret):
            self.assertNotIn(value, str([alert, rows]))

    def test_list_brief_is_returned_before_dispatch(self):
        code, result = _post("/api/super/chat", {"text": "task: 1. Audit coverage\n2. Add a parser"})
        self.assertEqual(code, 200)
        self.assertEqual(result["intent"], "split")
        self.assertEqual(store.state["messages"], [])

    def test_shadow_mode_logs_counterfactuals_filters_noise_and_does_not_mutate(self):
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

    def test_the_same_chatter_is_counted_once_across_ticks(self):
        with store.lock:
            store.state["orchEvents"]["pending"] = [
                {"thread": "T03", "decision": "rest", "line": "T03 rests", "at": 1.0, "level": "normal"}]
        def total():
            return store.state["superAgent"]["noiseFilteredTotal"]
        super_agent.tick()
        first = total()
        self.assertGreaterEqual(first, 1)
        super_agent.tick()
        super_agent.tick()
        self.assertEqual(total(), first, "the same queued item is not counted again on every tick")
        with store.lock:
            store.state["orchEvents"]["pending"].append(
                {"thread": "T03", "decision": "waits", "line": "T03 waits", "at": 2.0, "level": "normal"})
        super_agent.tick()
        self.assertEqual(total(), first + 1)
        super_agent.tick()
        self.assertEqual(total(), first + 1)

    def test_a_scoped_orchestrators_delegated_decisions_are_not_counted_as_noise(self):
        # a scoped orchestrator's queue carries every kind the board routes to it; only the chatter (rests, handoffs,
        # waits) is noise, never an ask-user, pause or complete it still has to act on
        oid = multi_orch.spawn_scoped(["T03"], summary="one")["orch_id"]
        with store.lock:
            store.state["orchestrators"][oid]["pending_events"] = [
                {"thread": "T03", "decision": kind, "line": f"T03 {kind}", "at": 1.0, "level": "soon"}
                for kind in ("ask-user", "pause", "complete", "park")]
        keys = super_agent._orch_noise_keys()
        self.assertEqual({k for k in keys if k.startswith("ev:")}, set(), "delegated decisions are not chatter")
        with store.lock:
            chatter = {"thread": "T03", "decision": "rest", "line": "T03 rests", "at": 2.0, "level": "normal"}
            store.state["orchestrators"][oid]["pending_events"].append(dict(chatter))
            store.state["orchEvents"]["pending"].append(dict(chatter, mirrored=True))    # its mirror in ORCH's queue
        self.assertEqual({k for k in super_agent._orch_noise_keys() if k.startswith("ev:")},
                         {"ev:T03:rest:2.0:T03 rests"}, "the chatter counts, once with its mirror")

    def test_concurrent_ticks_run_one_at_a_time(self):
        import threading
        inside, overlap = [0], []
        real = super_agent._tick

        def slow(**kw):
            inside[0] += 1
            overlap.append(inside[0])
            threading.Event().wait(0.05)
            try:
                return real(**kw)
            finally:
                inside[0] -= 1
        super_agent._tick, original = slow, super_agent._tick
        try:
            ts = [threading.Thread(target=super_agent.tick) for _ in range(4)]
            [t.start() for t in ts]
            [t.join(10) for t in ts]
        finally:
            super_agent._tick = original
        self.assertEqual(max(overlap), 1)
        self.assertEqual(len(overlap), 4)

    def test_active_tick_skips_a_retire_that_is_no_longer_due(self):
        scoped = multi_orch.spawn_scoped(["T01", "T02"], summary="Finished batch")
        oid = scoped["orch_id"]
        super_agent.set_mode("active")
        stale = super_agent.evaluate_candidates(super_agent.aggregate_state())
        self.assertTrue(any(c["action"] == "retire_orchestrator" for c in stale))
        with store.lock:                           # the board moves on: a scoped thread is working again
            store.state["threads"]["T02"].update(status="working", run="running")
        self.assertFalse(super_agent._still_due(next(c for c in stale if c["action"] == "retire_orchestrator")))
        super_agent.tick()
        self.assertEqual(multi_orch.get_orchestrator(oid)["status"], "active")

    def test_shadow_mode_stops_the_boards_own_auto_retire_and_active_mode_does_it(self):
        scoped = multi_orch.spawn_scoped(["T01", "T02"], summary="Finished batch")
        oid = scoped["orch_id"]
        self.assertEqual(super_agent.get_mode(), "shadow")
        self.assertEqual(super_agent.retire_watch(), [])
        self.assertEqual(multi_orch.get_orchestrator(oid)["status"], "active")
        super_agent.set_mode("active")
        self.assertEqual(super_agent.retire_watch(), [oid])
        self.assertEqual(multi_orch.get_orchestrator(oid)["status"], "retired")

    def test_old_retired_orchestrators_are_pruned_to_a_cap(self):
        cap = multi_orch.MAX_RETIRED_KEPT
        with store.lock:
            reg = store.state["orchestrators"]
            for i in range(cap + 5):
                reg[f"old{i:03d}"] = {"orch_id": f"old{i:03d}", "role": "batch", "status": "retired",
                                      "retired_at": f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z", "scope_thread_ids": []}
        live = multi_orch.spawn_scoped(["T01"], summary="one")["orch_id"]
        multi_orch.retire(live)
        with store.lock:
            retired = [o for o, r in store.state["orchestrators"].items() if r.get("status") == "retired"]
        self.assertEqual(len(retired), cap)
        self.assertIn(live, retired)
        self.assertNotIn("old000", retired)
        self.assertIsNotNone(multi_orch.get_orchestrator("base"))

    def test_escalations_are_never_pushed_past_the_open_card_limit_by_other_cards(self):
        repo = store.board_store()
        assert isinstance(repo, db.SqliteBoardStore)
        esc = result_cards.record_turn_card(
            "T03", store.state["threads"]["T03"], {"id": "m_e", "thread": "T03", "state": "answered", "answer": "decide"})
        assert esc is not None and esc["kind"] == "escalation"
        for i in range(super_agent.OPEN_CARD_LIMIT + 20):      # newer cards of other kinds, one thread each
            tid = f"X{i:03d}"
            with store.lock:
                store.state["threads"][tid] = {"id": tid, "title": "x", "status": "need", "run": "idle", "needs": "", "options": []}
            result_cards.record_turn_card(tid, store.state["threads"][tid],
                                          {"id": f"m{i}", "thread": tid, "state": "answered", "answer": "ok"})
        cards = super_agent._safe_open_cards()
        self.assertEqual(len(cards), super_agent.OPEN_CARD_LIMIT)
        self.assertEqual(cards[0]["card_id"], esc["card_id"])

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


class TestSuperFederatedRollup(unittest.TestCase):
    def test_federated_nodes_join_the_registry_rollup_by_name_and_escalate_when_unhealthy(self):
        from board import federation
        registry = fleet.Registry(config.STATE_FILE.with_name("board.db"))
        registry.put("vps-east-1", state="healthy", address="192.0.2.9", tailnet_host="vps-east-1")
        registry.put("peer-a", state="healthy", address="192.0.2.10", tailnet_host="peer-a")
        view = {"role": "master", "board": "main", "summary": {"boards_total": 3},
                "nodes": [{"board": "main", "self": True, "healthy": True},
                          {"board": "peer-a", "self": False, "healthy": False},
                          {"board": "peer-b", "self": False, "healthy": True}], "threads": []}
        real = federation.fleet_view
        federation.fleet_view = lambda **_: view
        try:
            roll = super_agent._safe_fleet_rollup()
        finally:
            federation.fleet_view = real
        self.assertEqual(roll["unhealthy"], ["peer-a"], "a federated peer overrides its registry row by name")
        self.assertEqual(roll["total"], 4)                           # vps-east-1 + main + peer-a + peer-b, no duplicate
        self.assertEqual(roll["healthy"], 3)
        self.assertEqual(roll["federated_role"], "master")
        self.assertEqual(len(roll["federated_nodes"]), 3)
        self.assertEqual(roll["federated_summary"], {"boards_total": 3})

    def test_a_board_without_federation_keeps_the_registry_only_rollup(self):
        roll = super_agent._safe_fleet_rollup()
        self.assertNotIn("federated_role", roll)
        self.assertEqual(set(roll) & {"total", "healthy", "unhealthy"}, {"total", "healthy", "unhealthy"})


class TestSuperPrimaryChannel(unittest.TestCase):
    """Orchestrator-only intake, critical-only user feed, 1..N spawning, routine Needs You settlement and the durable
    user <-> Super chat, over real HTTP and the real SQLite store."""

    def setUp(self):
        TestSuperAgent.setUp(self)

    # -- 1. orchestrator-only inbox
    def test_critical_retries_count_once_per_thread_over_http(self):
        from board import stats
        offset = len(stats._decision_log())
        for tid, fresh in [("T01", True), ("T01", False), ("T02", True)]:
            code, out = _post("/api/super/inbox", {"message": "Approval needed", "severity": "critical",
                                                  "refs": {"thread_id": tid}}, agent="ORCH", cookie=False)
            self.assertEqual(code, 200, out)
            self.assertEqual(out["escalated"], fresh)
        rows = [r for r in stats._decision_log()[offset:] if stats.super_surfaced(r)]
        self.assertEqual([r["thread"] for r in rows], ["T01", "T02"])
        box = store.board_store().read_state()["superAgent"]
        self.assertEqual([i["refs"]["thread_id"] for i in box["feed"]], ["T01", "T02"])

    def test_shadow_tick_keeps_free_text_out_and_does_not_count_preview_alerts(self):
        from board import stats
        offset = len(stats._decision_log())
        store.state["permissions"] = [{"id": "p1", "thread": "T03", "state": "waiting", "tool": "Bash",
                                       "rule": "private-rule"}]
        repo = store.board_store()
        assert isinstance(repo, db.SqliteBoardStore)
        repo.upsert_result_card({"created_at": store.now(), "turn_id": "turn-1", "card_id": "c1", "thread_id": "T03", "kind": "escalation",
                                  "title": "private-title", "summary": "x", "status": "open", "artifacts": [],
                                  "actions": []})
        first = super_agent.tick()
        self.assertNotIn("private-", str(first))
        for _ in range(26):
            super_agent.tick(force_digest=True)
        self.assertEqual(super_agent.tick()["emitted"], [])
        rows = [r for r in stats._decision_log()[offset:] if stats.super_surfaced(r)]
        self.assertEqual(rows, [], "shadow previews must not add decisions")
        self.assertNotIn("private-", str(rows))

    def test_inbox_takes_orchestrators_and_refuses_worker_threads(self):
        scoped = multi_orch.spawn_scoped([], summary="pool", allow_empty_scope=True)
        oid = scoped["orch_id"]
        before = store.state["superAgent"].get("noiseFilteredTotal", 0)

        code, out = _post("/api/super/inbox", {"message": "batch 3 of 5 green", "kind": "progress"}, agent="ORCH", cookie=False)
        self.assertEqual(code, 200, out)
        self.assertEqual(out["sender"], "ORCH")
        self.assertFalse(out["escalated"])

        code, out = _post("/api/super/inbox", {"message": "scope is idle", "severity": "warning"}, agent=oid, cookie=False)
        self.assertEqual(code, 200, out)
        self.assertEqual(out["sender"], oid)

        code, out = _post("/api/super/inbox", {"message": "let me talk to Super"}, agent="T03", cookie=False)
        self.assertEqual(code, 403, out)
        self.assertIn("never directly from worker threads", out["error"])
        # ORCH cannot launder a worker thread's message either, and the page cannot name a worker as sender.
        code, _ = _post("/api/super/inbox", {"sender": "T03", "message": "relayed"}, agent="ORCH", cookie=False)
        self.assertEqual(code, 403)
        code, _ = _post("/api/super/inbox", {"sender": "T42", "message": "from the page"})
        self.assertEqual(code, 403)
        with self.assertRaises(PermissionError):
            super_agent.ingest_orchestrator_message("T01", "direct")

        box = store.state["superAgent"]
        self.assertEqual(box["noiseFilteredTotal"], before + 2, "routine reports only count as noise")
        self.assertEqual([i["sender"] for i in box["orchInbox"]], ["ORCH", oid])
        self.assertFalse(any(i.get("kind") == "escalation" for i in box["feed"]), "routine reports never reach the user")

        code, out = _post("/api/super/inbox", {"sender": oid, "message": "production deploy failed twice",
                                               "kind": "deploy_failed", "severity": "critical", "refs": {"thread_id": "T03"}})
        self.assertEqual(code, 200, out)
        self.assertTrue(out["escalated"])
        esc = [i for i in store.state["superAgent"]["feed"] if i["kind"] == "escalation"]
        self.assertEqual(len(esc), 1)
        self.assertEqual(esc[0]["tier"], 2)
        self.assertIn("production deploy failed twice", esc[0]["message"])

        # the inbox is kept in board.db
        store.save_and_push()
        reloaded = store.board_store().read_state()
        self.assertEqual(len(reloaded["superAgent"]["orchInbox"]), 3)

    # -- 2. critical-only feed
    def test_feed_critical_only_returns_only_tier2_escalations(self):
        super_agent.tick(force_digest=True)
        super_agent.ingest_orchestrator_message("ORCH", "quota exhausted on every engine", severity="critical")
        super_agent.ingest_orchestrator_message("ORCH", "routine progress", severity="info")
        code, full, _ = _post.request("/api/super/feed?limit=50")
        self.assertEqual(code, 200)
        self.assertTrue(any(i["kind"] == "digest" for i in full["feed"]))
        self.assertIn("needs_you_triage", full)
        self.assertGreaterEqual(full["critical_count"], 1)
        code, crit, _ = _post.request("/api/super/feed?critical_only=1&limit=50")
        self.assertEqual(code, 200, crit)
        self.assertTrue(crit["feed"])
        for item in crit["feed"]:
            self.assertEqual(item["tier"], 2)
            self.assertNotEqual(item["kind"], "digest")
        self.assertEqual(crit["critical_count"], len(crit["feed"]))

    # -- 3. spawning 50 orchestrators, local and cloud
    def test_spawning_fifty_orchestrators_local_and_cloud(self):
        self.assertGreaterEqual(multi_orch.MAX_ACTIVE_SCOPED, 64)
        code, out = _post("/api/super/orchestrators/spawn", {"count": 25, "cloud": True, "engine": "claude",
                                                             "tags": ["Fleet", "wave-1"], "capability_profile": "code"})
        self.assertEqual(code, 200, out)
        code2, out2 = _post("/api/super/orchestrators/spawn", {"count": 25, "cloud": False, "capability_profile": "review",
                                                               "summary": "local review pool"})
        self.assertEqual(code2, 200, out2)
        made = out["orchestrators"] + out2["orchestrators"]
        self.assertEqual(len(made), 50)
        self.assertEqual(len({o["orch_id"] for o in made}), 50)
        for o in out["orchestrators"]:
            self.assertEqual((o["where"], o["cloud"], o["engine"], o["tags"], o["capability_profile"]),
                             ("cloud", True, "claude", ["fleet", "wave-1"], "code"))
        for o in out2["orchestrators"]:
            self.assertEqual((o["where"], o["cloud"], o["capability_profile"]), ("local", False, "review"))
        self.assertEqual(out2["summary"]["active_scoped"], 50)
        self.assertEqual(out2["summary"]["cloud"], 25)
        listed = multi_orch.list_orchestrators(include_retired=False)
        self.assertEqual(sum(1 for o in listed if o["role"] == "batch"), 50)
        # a batch that would pass the cap is refused whole; a bad profile is a 400
        code3, out3 = _post("/api/super/orchestrators/spawn", {"count": multi_orch.active_cap() - 49})
        self.assertEqual(code3, 409, out3)
        self.assertEqual(multi_orch.active_scoped_count(), 50)
        code4, _ = _post("/api/super/orchestrators/spawn", {"count": 1, "capability_profile": "root"})
        self.assertEqual(code4, 400)
        # the older route takes the new fields too, and a worker thread may not use Super's spawn
        code5, out5 = _post("/api/orchestrators/spawn", {"scope_thread_ids": [], "allow_empty_scope": True, "cloud": True,
                                                         "model": "claude-sonnet", "tags": "a,b"})
        self.assertEqual(code5, 200, out5)
        self.assertEqual((out5["orchestrator"]["where"], out5["orchestrator"]["tags"]), ("cloud", ["a", "b"]))
        code6, _ = _post("/api/super/orchestrators/spawn", {"count": 1}, agent="T03", cookie=False)
        self.assertEqual(code6, 403)

    # -- 4. routine Needs You settlement
    def _needs_you_board(self):
        now = store.now()
        repo = store.board_store()
        with store.lock:
            th = store.state["threads"]
            base = {"status": "need", "run": "idle", "needs": "", "options": [], "complete": True, "kind": "work"}
            th["T10"] = {**base, "id": "T10", "title": "routine finished A"}
            th["T11"] = {**base, "id": "T11", "title": "waits on a permission"}
            th["T12"] = {**base, "id": "T12", "title": "asks the user", "needs": "Which database should I use?",
                         "lastDecision": {"kind": "ask-user", "at": now}}
            th["T13"] = {**base, "id": "T13", "title": "has an escalation card"}
            th["T14"] = {**base, "id": "T14", "title": "routine finished B"}
            for tid in ("T10", "T11", "T12", "T13", "T14"):
                store.state["messages"].append({"id": f"m_{tid}", "thread": tid, "state": "answered", "text": "go",
                                                "answer": "DONE: finished.", "summary": "finished", "at": now})
            store.state["permissions"].append({"id": "perm_t11", "thread": "T11", "state": "waiting", "tool": "Bash",
                                               "rule": "deploy"})
        repo.upsert_result_card({"card_id": "rc-t13", "thread_id": "T13", "turn_id": "turn-1", "kind": "escalation",
                                 "title": "needs a human", "summary": "x", "status": "open", "artifacts": [],
                                 "actions": [], "created_at": now})
        card = result_cards.record_turn_card("T10", store.state["threads"]["T10"],
                                             {"id": "m_T10", "thread": "T10", "state": "answered", "answer": "finished"})
        return card

    def test_routine_needs_you_is_a_counterfactual_in_shadow_and_settled_in_active(self):
        card = self._needs_you_board()
        tri = super_agent.aggregate_state()["needs_you_triage"]
        self.assertEqual(tri["routine_ids"], ["T10", "T14"])
        self.assertEqual(tri["total_need"], 6)                     # T03 + T10..T14
        self.assertEqual(tri["real_escalations"], 4)

        res = super_agent.tick()
        self.assertEqual(res["mode"], "shadow")
        cf = [c for c in res["counterfactuals"] if c["action"] == "settle_routine_needs_you"]
        self.assertEqual(sorted(c["target"] for c in cf), ["T10", "T14"])
        self.assertTrue(all(c["would_execute"] and c["would_suppress_from_needs_you"] for c in cf))
        self.assertEqual(store.state["threads"]["T10"]["status"], "need", "shadow mode closes nothing")

        super_agent.set_mode("active")
        res = super_agent.tick()
        settled = sorted(e["target"] for e in res["executed"] if e["action"] == "settle_routine_needs_you")
        self.assertEqual(settled, ["T10", "T14"])
        for tid in ("T10", "T14"):
            t = store.state["threads"][tid]
            self.assertEqual((t["status"], t["outcome"], t["doneBy"]), ("done", "accepted", "super"))
        for tid in ("T03", "T11", "T12", "T13"):
            self.assertEqual(store.state["threads"][tid]["status"], "need", f"{tid} is a real escalation")
        self.assertIsNotNone(card)
        self.assertEqual(card["kind"], "turn_result")
        self.assertEqual(result_cards.get_card(card["card_id"])["status"], "settled")
        self.assertEqual(result_cards.get_card("rc-t13")["status"], "open")
        self.assertEqual(store.state["superAgent"]["settledNeedsYouTotal"], 2)
        self.assertTrue(any(d.get("decision") == "super-settle-needs-you" for d in store.recent_decisions("T10", 20)))
        code, feed, _ = _post.request("/api/super/feed")
        self.assertEqual(code, 200)
        self.assertEqual(feed["needs_you_triage"]["routine_settleable"], 0)
        self.assertEqual(feed["needs_you_triage"]["settled_by_super_total"], 2)

    # -- 5. durable chat
    def test_supervisor_preference_round_trip(self):
        path = "/api/super/full-screen"
        self.assertEqual(_post(path, {"enabled": "false"})[0], 400)
        for enabled in (True, False):
            self.assertEqual(_post(path, {"enabled": enabled}), (200, {"fullScreen": enabled}))
            code, chat, _ = _post.request("/api/super/chat")
            self.assertEqual(code, 200)
            self.assertIs(chat["fullScreen"], enabled)
            self.assertIs(store.board_store().read_state()["superAgent"]["fullScreen"], enabled, "kept in board.db")
        for bad in ({}, {"enabled": 1}, {"enabled": None}):
            self.assertEqual(_post(path, bad)[0], 400, bad)
        # a worker's agent call is not the page: it can't flip the owner's layout
        self.assertEqual(_post(path, {"enabled": True}, agent="T03", cookie=False)[0], 403)
        self.assertIs(super_agent.get_chat()["fullScreen"], False)

    def test_chat_is_durable_and_hides_orchestrator_chatter(self):
        store.log_decision({"thread": "ORCH", "decision": "events", "source": "rule", "message": "Events (board, 10:00)"})
        super_agent.ingest_orchestrator_message("ORCH", "Review round 4 started", kind="review-round")
        code, out = _post("/api/super/chat", {"text": "status"})
        self.assertEqual(code, 200, out)
        self.assertTrue(out["ok"])
        self.assertIn("working", out["reply"])
        code, out = _post("/api/super/chat", {"text": "spawn 2 cloud orchestrators"})
        self.assertEqual(code, 200, out)
        self.assertIn("Spawned 2 cloud", out["reply"])
        self.assertEqual(out["chat"]["orchestrators_summary"]["cloud"], 2)
        code, out = _post("/api/super/chat", {"text": "go active"})
        self.assertEqual(code, 200, out)
        self.assertEqual(super_agent.get_mode(), "active")
        code, _ = _post("/api/super/chat", {"text": "   "})
        self.assertEqual(code, 400)
        code, _ = _post("/api/super/chat", {"text": "hi"}, agent="T03", cookie=False)
        self.assertEqual(code, 403)

        # reload from SQLite: the conversation comes back
        store.save_and_push()
        reloaded = store.board_store().read_state()
        with store.lock:
            store.state["superAgent"] = reloaded["superAgent"]
        code, chat, _ = _post.request("/api/super/chat")
        self.assertEqual(code, 200, chat)
        texts = [m["text"] for m in chat["messages"]]
        self.assertEqual([m["role"] for m in chat["messages"]], ["user", "super"] * 3)
        self.assertEqual(texts[0], "status")
        self.assertEqual(chat["mode"], "active")
        self.assertGreaterEqual(chat["noise_filtered"], 1)
        joined = " ".join(texts).lower()
        for chatter in ("events (board", "review round 4"):
            self.assertNotIn(chatter, joined)
        for key in ("critical_alerts", "needs_you_triage", "orchestrators_summary"):
            self.assertIn(key, chat)
        self.assertLessEqual(len(super_agent.get_chat(limit=1000)["messages"]), super_agent.MAX_CHAT_TURNS)

    # -- 6. the playbook in the chat: delegation, sketch-first, waves, cleanup, receipts, crisp replies
    def test_chat_follows_the_playbook(self):
        store.procs["ORCH"] = object()                # ORCH is mid-run: routed work queues behind it, nothing starts
        try:
            out = super_agent.post_chat("implement a retry queue for flaky cloud starts")
            self.assertEqual(out["intent"], "route")
            self.assertIn("/#ORCH", out["reply"])
            out = super_agent.post_chat("steer: keep it behind a setting")
            self.assertEqual(out["intent"], "steer")
            out = super_agent.post_chat("restyle the Super header on mobile")
            self.assertEqual(out["intent"], "sketch-gate")
            self.assertIn("three options", out["reply"])
            out = super_agent.post_chat("restyle the Super header: go with option 2")
            self.assertEqual(out["intent"], "route")
        finally:
            store.procs.pop("ORCH", None)
        with store.lock:
            orch_texts = [m["text"] for m in store.state["messages"] if m.get("thread") == "ORCH"]
        self.assertTrue(any("retry queue" in t and t.startswith("From the user, via Super") for t in orch_texts))
        self.assertTrue(any(t.startswith("Steer from the user") and "behind a setting" in t for t in orch_texts))
        self.assertFalse(any("header on mobile" in t for t in orch_texts), "no UI edit before a sketch is picked")
        self.assertTrue(any("option 2" in t for t in orch_texts))

        out = super_agent.post_chat("wave: T1 board/a.py board/b.py; T2 board/c.py; T3 board/a.py")
        self.assertEqual(out["intent"], "wave")
        self.assertIn("2 wave(s), zero file conflicts: wave 1: T1, T2 · wave 2: T3", out["reply"])

        out = super_agent.post_chat("cleanup")
        self.assertEqual(out["intent"], "cleanup")
        self.assertIn("Nothing to clean up", out["reply"])
        self._needs_you_board()
        out = super_agent.post_chat("clean up please")
        self.assertEqual(out["intent"], "cleanup")
        self.assertIn("settled 2 routine item(s)", out["reply"])
        self.assertIn("/#T10", out["reply"])
        self.assertIn("Receipt: cleanup", out["reply"])
        out = super_agent.post_chat("rules")
        self.assertIn("sketch-first", out["reply"])
        for m in super_agent.get_chat(limit=200)["messages"]:
            if m["role"] == "super":
                self.assertLessEqual(len(m["text"]), super_playbook.MAX_REPLY_CHARS)

    # -- 7. rapid messages are answered strictly in order, one reply each
    def test_concurrent_messages_are_answered_in_arrival_order(self):
        texts = [f"status {i}" for i in range(12)]
        results: list[dict] = []
        lock = threading.Lock()
        start = threading.Barrier(len(texts))

        def send(text):
            start.wait()
            res = super_agent.post_chat(text)
            with lock:
                results.append(res)

        workers = [threading.Thread(target=send, args=(t,)) for t in texts]
        for w in workers:
            w.start()
        for w in workers:
            w.join(60)
        self.assertEqual(len(results), len(texts))
        msgs = super_agent.get_chat(limit=200)["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "super"] * len(texts))
        seqs = []
        for user, reply in zip(msgs[::2], msgs[1::2], strict=True):
            self.assertEqual(reply["meta"]["reply_to"], user["id"])
            self.assertEqual(reply["meta"]["seq"], user["meta"]["seq"])
            seqs.append(user["meta"]["seq"])
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(sorted(m["text"] for m in msgs[::2]), sorted(texts))
        self.assertTrue(any(r["queued_ms"] > 0 for r in results))

    # -- 8. forks: their own branch, isolated from the main channel and each other (real HTTP)
    def test_forks_are_isolated_branches(self):
        _post("/api/super/chat", {"text": "status"})
        code, out = _post("/api/super/chat", {"text": "round"})
        self.assertEqual(code, 200, out)
        self.assertEqual(out["intent"], "round")
        first_reply = out["chat"]["messages"][1]["id"]
        code, fa = _post("/api/super/chat/fork", {"label": "plan a"})
        self.assertEqual(code, 200, fa)
        self.assertEqual(fa["fork"]["turns"], 4)
        code, fb = _post("/api/super/chat/fork", {"from_turn": first_reply, "label": "plan b"})
        self.assertEqual(code, 200, fb)
        self.assertEqual(fb["fork"]["turns"], 2)
        a, b = fa["fork"]["id"], fb["fork"]["id"]

        code, out = _post("/api/super/chat", {"text": "only in fork a", "fork": a})
        self.assertEqual(code, 200, out)
        self.assertEqual(out["chat"]["fork"], a)
        code, out = _post("/api/super/chat", {"text": "go active", "fork": b})
        self.assertEqual(out["intent"], "fork-plan")
        self.assertEqual(super_agent.get_mode(), "shadow", "a fork never changes the board")
        # heavy work and a UI change whose sketch is picked would go to ORCH from the main channel: a fork only plans
        store.procs["ORCH"] = object()                # ORCH is mid-run: anything routed would queue, nothing starts
        try:
            for text in ("implement a retry queue only in fork b", "restyle the Super header: go with option 2 in fork b"):
                code, out = _post("/api/super/chat", {"text": text, "fork": b})
                self.assertEqual(code, 200, out)
                self.assertEqual(out["intent"], "fork-plan", text)
                self.assertIn("(delegate)", out["reply"])
        finally:
            store.procs.pop("ORCH", None)
        with store.lock:
            self.assertFalse([m for m in store.state["messages"] if m.get("thread") == "ORCH"],
                             "a fork never hands work to ORCH")

        main = super_agent.get_chat(limit=200)
        fork_a = super_agent.get_chat(limit=200, fork=a)
        fork_b = super_agent.get_chat(limit=200, fork=b)
        self.assertEqual(len(main["messages"]), 4)
        self.assertNotIn("only in fork a", " ".join(m["text"] for m in main["messages"]))
        self.assertNotIn("only in fork a", " ".join(m["text"] for m in fork_b["messages"]))
        self.assertEqual(len(fork_a["messages"]), 6)
        self.assertEqual(len(fork_b["messages"]), 8)
        self.assertEqual({f["id"] for f in main["forks"]}, {a, b})

        code, _ = _post("/api/super/chat", {"text": "hi", "fork": "fk_missing"})
        self.assertEqual(code, 404)
        code, _ = _post("/api/super/chat/fork", {"from_turn": "sc_missing"})
        self.assertEqual(code, 404)
        code, _, _ = _post.request("/api/super/chat?fork=fk_missing")
        self.assertEqual(code, 404)
        code, out = _post("/api/super/chat/fork", {"drop": a})
        self.assertEqual(code, 200, out)
        self.assertEqual([f["id"] for f in super_agent.get_chat()["forks"]], [b])

    def test_model_delegation_in_a_fork_stays_a_plan(self):
        settings = TMP / "fork-settings.json"
        settings.write_text(json.dumps({"engines": {"super": "fixture-agent"}}))
        script = TMP / "fork-driver.py"
        script.write_text("""import json, sys
assert 'Current owner request: Please take this further' in sys.stdin.read()
print(json.dumps({'event': 'result', 'result': {'response': json.dumps({'tool': 'delegate'})}}))
""")
        _, created = _post("/api/super/chat/fork", {"label": "explore"})
        fork = created["fork"]["id"]
        with patch.object(config, "SETTINGS_FILE", settings), patch.dict(
                os.environ, BOARD_FIXTURE_AGENT="1", BOARD_FIXTURE_AGENT_CMD=str(script),
                BOARD_FIXTURE_DECIDER_MODE="subprocess"):
            code, out = _post("/api/super/chat", {"text": "Please take this further", "fork": fork})
        self.assertEqual(code, 200, out)
        self.assertEqual(out["intent"], "fork-plan")
        self.assertIn("(delegate)", out["reply"])
        self.assertFalse(any(m.get("thread") == "ORCH" for m in store.state["messages"]))

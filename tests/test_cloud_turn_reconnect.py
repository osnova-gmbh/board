"""Synthetic native events exercise admission, result collection and uncertain acknowledgement in board.db."""
import concurrent.futures
from contextlib import closing
import hashlib
import json
import io
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

TEMP = tempfile.TemporaryDirectory(prefix="board-reconnect-")
os.environ["BOARD_DATA"] = str(pathlib.Path(TEMP.name) / "data")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import cloudobserve, cloudturns, config, limits, runs, store, web
from board.db import SqliteBoardStore
from board.engines import codex as local_codex, codex_cloud
from board.engines.base import RunContext
from board.runners import codex_cloud_runner as relay


class Reconnect(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TEMP.name)
        self.addCleanup(self.temp.cleanup)
        self.folder = pathlib.Path(self.temp.name)
        self.tid = self.folder.name
        self.thread = {"id": self.tid, "cloud": True, "engine": "codex", "cloudProvider": "codex",
                       "cloudSid": "remote", "cloudModel": "saved-model", "cloudPick": "saved-model",
                       "cloudEnv": "saved-env", "cloudSessionEnv": "saved-env", "cwd": str(self.folder), "run": "idle"}
        self.msg = {"principal": "user", "id": "m1", "thread": self.tid, "state": "queued", "text": "work"}
        store.state["threads"], store.state["messages"] = {self.tid: self.thread}, [self.msg]
        self.cfg = {"codex": "unused", "cwd": str(self.folder), "session": "remote", "model": "saved-model",
                    "environment": "saved-env", "text": "work", "stop_file": str(self.folder / "stop"),
                    "request_guard": str(cloudturns.guard(self.tid)), "thread": self.tid, "message": "m1", "run": "r1"}
        self.addCleanup(lambda: shutil.rmtree(cloudturns.guard(self.tid), ignore_errors=True))
        p = mock.patch.object(cloudobserve.summaries, "summarize_then_settle")
        self.mock_summarize = p.start()
        self.addCleanup(p.stop)

    def _clear_active_guard(self):
        th = hashlib.sha256(self.tid.encode()).hexdigest()
        with closing(sqlite3.connect(config.DATA / "board.db")) as con, con:
            con.execute("DELETE FROM runs WHERE thread_hash=? AND kind='guard' AND state='active'", (th,))

    def _corrupt_active_guard(self, payload: str):
        th = hashlib.sha256(self.tid.encode()).hexdigest()
        with closing(sqlite3.connect(config.DATA / "board.db")) as con, con:
            con.execute(
                "UPDATE runs SET payload_json=?, rev=rev+1 WHERE thread_hash=? AND kind='guard' AND state='active'",
                (payload, th),
            )

    def _run_audit(self, run_id: str) -> dict:
        th = hashlib.sha256(self.tid.encode()).hexdigest()
        rh = hashlib.sha256(run_id.encode()).hexdigest()
        row = SqliteBoardStore(config.DATA / "board.db").get_cloud_run_record(th, rh)
        self.assertIsNotNone(row)
        return json.loads(row["payload_json"])

    def child(self, body):
        script = self.folder / "provider.py"
        script.write_text("import json, sys\nsys.stdin.read()\n" + body, encoding="utf-8")
        events = []
        # The Windows venv launcher is a separate process. The stdlib-only
        # provider can run directly so the watcher's wait covers its stderr.
        python = sys._base_executable if os.name == "nt" else sys.executable
        with mock.patch.object(relay, "arguments", return_value=[python, "-I", str(script)]), \
                mock.patch.object(relay, "emit", events.append):
            code = relay.run(self.cfg)
        return code, events

    def legacy(self, events=()):
        folder = config.DATA / "runs" / f"{self.tid}-r1"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "run.json").write_text(json.dumps({**self.cfg, "standalone": False, "stop_file": str(folder / "stop")}), encoding="utf-8")
        log = config.LOGS / f"{self.tid}-r1.jsonl"
        log.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
        self.thread.update(runId="r1", log=str(log))
        return folder

    def dead_claim(self):
        import subprocess
        result = subprocess.run([sys.executable, "-c", "import json,sys; from board import cloudturns; cloudturns.claim(json.loads(sys.argv[1]))",
                                 json.dumps(self.cfg)], cwd=config.HERE, env={**os.environ, "BOARD_DATA": str(config.DATA)},
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((cloudturns.guard(self.tid) / "request.json").exists())

    def abandon_request(self, *, cookie=True, agent="", save_failure=False, **body):
        class Request(web.H):
            def _agent(self):
                return agent
            def _agent_refused(self, *args):
                pass
            def _json(self, code, payload):
                self.out = (code, payload)
            def _refuse(self, code, message):
                return self._json(code, {"error": message})
        request = object.__new__(Request)
        request.path = "/api/threads/cloud-request/abandon"
        raw = json.dumps({"thread": self.tid, "run": "r1", "reason": "abandon locally; remote state is unknown",
                          "acknowledge_remote_unknown": True, **body}).encode()
        request.rfile = io.BytesIO(raw)
        request.headers = {"Content-Length": str(len(raw)), "Host": f"127.0.0.1:{config.PORT}",
                           "Origin": f"http://127.0.0.1:{config.PORT}"}
        if cookie:
            request.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        with mock.patch.object(store, "save_and_push", side_effect=OSError("save failed") if save_failure else None), \
                mock.patch.object(runs, "spawn", side_effect=AssertionError("must not submit")):
            request.do_POST()
        return request.out

    def test_read_only_history_requires_a_matching_terminal_turn_and_survives_restart(self):
        self.legacy()
        self.dead_claim()
        path = cloudturns.guard(self.tid)
        cloudturns.receipt(path, turn="original")
        page = {"turn": {"id": "other", "status": "completed"}, "items": [
            {"turnId": "original", "item": {"type": "agentMessage", "phase": "final_answer", "text": "finished"}}]}
        result = {"session": "remote", "history": [page]}
        with mock.patch.object(cloudobserve, "read", side_effect=lambda *args: json.dumps(result)) as reader:
            cloudobserve.observe(self.tid, "client")
            self.assertTrue(cloudturns.has_guard(self.tid))
            page["turn"].update(id="original", status="inProgress")
            cloudobserve.observe(self.tid, "client")
            self.assertTrue(self.thread["observingCloud"])
            self.assertTrue(cloudturns.has_guard(self.tid))
            page["turn"]["status"] = "completed"
            cloudobserve.observe(self.tid, "client")
            reader.assert_called_with("client", self.thread["cwd"], "remote", "original")
        self.assertEqual(self.msg["answer"], "finished")
        self.assertFalse(cloudturns.has_guard(self.tid))
        self.assertFalse((path / "request.json").exists())
        self.assertTrue(cloudturns.reason(self.tid, self.thread, "m1"))
        self.assertFalse(cloudturns.reason(self.tid, self.thread, "next"))

    def test_recovered_result_preserves_failed_history_and_replays_without_duplicates(self):
        self.legacy()
        self.msg.update(state="failed", answer="local watcher ended", answeredAt=store.now())
        store.flush()
        self.dead_claim()
        path = cloudturns.guard(self.tid)
        cloudturns.receipt(path, turn="original")
        result = {"session": "remote", "history": [
            {"turn": {"id": "original", "status": "completed"}, "items": [
                {"turnId": "original", "item": {"type": "agentMessage", "phase": "final_answer", "text": "finished"}}]}]}
        # Only the external history response and guard-retirement fault are
        # injected. Snapshot writes, reloads and SQLite runs rows remain real.
        with mock.patch.object(cloudobserve, "read", return_value=json.dumps(result)):
            with mock.patch.object(cloudturns, "completed", side_effect=RuntimeError("retirement interrupted")):
                with self.assertRaisesRegex(RuntimeError, "retirement interrupted"):
                    cloudobserve.observe(self.tid, "client")
            before = store.board_store().read_state()
            self.assertEqual(len(before["messages"]), 2)
            self.assertEqual(before["messages"][0]["id"], "m1")
            self.assertEqual(before["messages"][0]["answer"], "local watcher ended")
            self.assertEqual(before["messages"][1]["answer"], "finished")
            cloudobserve.observe(self.tid, "client")
        # Summary scheduling begins only after the guard retires.
        self.assertNotIn("summarizing", before["messages"][1])
        before["messages"][1]["summarizing"] = True
        self.assertEqual(store.load()["messages"], before["messages"])
        self.assertFalse(cloudturns.has_guard(self.tid))

    def test_observe_never_claims_an_unrelated_active_turn(self):
        record = {"session": "remote", "client_message": "mine"}
        items = [{"turnId": "a", "item": {"type": "userMessage", "clientId": "other"}},
                 {"turnId": "a", "item": {"type": "agentMessage", "phase": "final_answer", "text": "result"}}]
        data = {"session": "remote", "history": [{"turn": {"id": "a", "status": "completed"}, "items": items}]}
        self.assertIsNone(cloudobserve.match(record, data))
        items[0]["item"]["clientId"] = "mine"
        self.assertEqual(cloudobserve.match(record, data), "result")
        data["session"] = "wrong"
        self.assertIsNone(cloudobserve.match(record, data))

    def test_failed_or_stopped_quotes_do_not_establish_a_remote_request(self):
        for state in ("failed", "stopped"):
            for answer in ("remote thread already has an active turn", "Check Cloud thread X (message Y)"):
                with self.subTest(state=state, answer=answer):
                    self.msg.update(state=state, answer=answer, launchSkills=[])
                    self.assertEqual(cloudturns.reason(self.tid, self.thread), "")

    def test_legacy_requires_this_native_launch_and_its_incomplete_log(self):
        self.legacy([{"type": "item.completed", "item": {"type": "agent_message", "text": "Check Cloud thread X (message Y)"}},
                     {"type": "turn.completed"}])
        self.msg.update(state="failed", answer="remote thread already has an active turn")
        self.assertEqual(cloudturns.reason(self.tid, self.thread), "")
        folder = self.legacy()
        self.assertIn("unresolved", cloudturns.reason(self.tid, self.thread))
        pathlib.Path(self.thread["log"]).write_bytes(bytes([255]))
        self.assertIn("unresolved", cloudturns.reason(self.tid, self.thread))
        cfg = json.loads((folder / "run.json").read_text())
        cfg["thread"] = "other-thread"
        (folder / "run.json").write_text(json.dumps(cfg))
        self.assertEqual(cloudturns.reason(self.tid, self.thread), "")

    def test_a_real_local_codex_launch_is_not_a_native_cloud_receipt(self):
        folder = self.legacy()
        cfg = local_codex.ENGINE._config(self.thread, "quoted: remote thread already has an active turn", folder)
        (folder / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.msg.update(state="failed", answer="Check Cloud thread X (message Y)")
        self.assertEqual(cloudturns.reason(self.tid, self.thread), "")

    def test_abandonment_requires_page_identity_matching_run_and_dead_watcher(self):
        self.dead_claim()
        for args, code in (({"cookie": False, "source": "user"}, 403),
                           ({"agent": "T-other"}, 403), ({"run": "stale"}, 409),
                           ({"acknowledge_remote_unknown": False}, 400)):
            with self.subTest(args=args):
                self.assertEqual(self.abandon_request(**args)[0], code)
                self.assertTrue(cloudturns.has_guard(self.tid))
        cloudturns.receipt(cloudturns.guard(self.tid), watcher_pid=os.getpid())
        self.assertEqual(self.abandon_request()[0], 409)

    def test_failed_save_keeps_guard_and_explicit_retry_can_finish(self):
        self.dead_claim()
        with self.assertRaises(OSError):
            self.abandon_request(save_failure=True)
        self.assertTrue(cloudturns.has_guard(self.tid))
        self.assertTrue(self.thread["hold"]["stop"])
        self.assertEqual(self.abandon_request()[0], 200)
        self.assertFalse(cloudturns.has_guard(self.tid))

    def half_abandoned(self, reason="first: abandon locally; remote state is unknown"):
        """The abandonment's first step (audit and tombstones in board.db) is saved, then the board ends before the
        stop hold reaches disk and before the guard is released."""
        store.flush()
        with store.lock:
            self.assertEqual(cloudturns.abandon(self.tid, "r1", reason), "")
        self.assertTrue(cloudturns.has_guard(self.tid))
        self.assertEqual(self._run_record("r1")["state"], "abandoning")

    def _run_record(self, run_id):
        th = hashlib.sha256(self.tid.encode()).hexdigest()
        rh = hashlib.sha256(run_id.encode()).hexdigest()
        return SqliteBoardStore(config.DATA / "board.db").get_cloud_run_record(th, rh)

    def restart(self):
        """A fresh board process on the same data: it loads board.db and runs the start-up resume."""
        import subprocess
        code = ("import json,sys; from board import cloudturns, store; store.state.clear(); store.state.update(store.load()); "
                "print(json.dumps(cloudturns.resume_abandons()))")
        result = subprocess.run([sys.executable, "-c", code], cwd=config.HERE, env={**os.environ, "BOARD_DATA": str(config.DATA)},
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        store.state.clear()
        store.state.update(store.load())
        self.thread = store.state["threads"][self.tid]
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_an_abandonment_cut_off_before_its_guard_was_released_finishes_after_a_restart(self):
        self.dead_claim()
        self.half_abandoned()
        self.assertEqual(self.restart(), [self.tid])
        self.assertFalse(cloudturns.has_guard(self.tid))
        self.assertEqual(self._run_record("r1")["state"], "abandoned")
        self.assertTrue(self.thread["hold"]["stop"])                 # saved before the guard was released
        self.assertEqual(next(m for m in store.state["messages"] if m["id"] == "m1")["state"], "stopped")
        self.assertTrue(cloudturns.reason(self.tid, self.thread, "m1").startswith("Cloud request already collected/retired"))
        self.assertTrue(cloudturns.seen(cloudturns.guard(self.tid), "m1"))   # the old message never runs again
        self.assertEqual(self.restart(), [])                         # a second restart finds nothing left to do

    def test_repeating_a_half_finished_abandonment_keeps_its_audit_and_finishes(self):
        self.dead_claim()
        self.half_abandoned()
        store.flush()                                                # the stop hold did reach disk this time
        store.state.clear()
        store.state.update(store.load())
        self.thread = store.state["threads"][self.tid]
        self.assertTrue(self.thread["hold"]["stop"])
        code, result = self.abandon_request(reason="second: try again")
        self.assertEqual(code, 200, result)
        self.assertFalse(cloudturns.has_guard(self.tid))
        audit = self._run_audit("r1")
        self.assertEqual(audit["reason"], "first: abandon locally; remote state is unknown")
        self.assertIsNone(audit["previous_hold"])                    # the hold before the abandonment, not its own
        self.assertEqual(self._run_record("r1")["state"], "abandoned")

    def _staged_by(self, by):
        """The saved audit of the half-finished abandonment names another party (on 20 Dec the decision engine had
        staged eleven of them)."""
        th = hashlib.sha256(self.tid.encode()).hexdigest()
        with closing(sqlite3.connect(config.DATA / "board.db")) as con, con:
            rows = con.execute("SELECT id, payload_json FROM runs WHERE thread_hash=? AND kind='run' AND state='abandoning'",
                               (th,)).fetchall()
            self.assertEqual(len(rows), 1)
            for rid, payload in rows:
                con.execute("UPDATE runs SET payload_json=? WHERE id=?", (json.dumps(dict(json.loads(payload), by=by)), rid))

    def test_an_abandonment_staged_by_a_party_that_may_not_abandon_finishes_on_a_persons_repeat(self):
        self.dead_claim()
        self.half_abandoned()
        self._staged_by("decision engine")
        self.assertEqual(self.restart(), [])                         # the start does not finish it on that party's word
        self.assertTrue(cloudturns.has_guard(self.tid))
        self.assertEqual(self._run_record("r1")["state"], "abandoning")
        code, result = self.abandon_request(reason="second: a person retires it")
        self.assertEqual(code, 200, result)
        self.assertFalse(cloudturns.has_guard(self.tid))
        self.assertEqual(self._run_record("r1")["state"], "abandoned")
        audit = self._run_audit("r1")
        self.assertEqual(audit["by"], "user")                        # the party whose word retired it
        self.assertEqual(audit["staged_by"], "decision engine")
        self.assertEqual(audit["reason"], "first: abandon locally; remote state is unknown")
        self.assertTrue(self.thread["hold"]["stop"])
        self.assertEqual(self.restart(), [])

    def test_a_newer_runs_guard_is_never_released_for_an_older_abandonment(self):
        self.dead_claim()
        self.half_abandoned()
        self._clear_active_guard()                                  # r1's guard went; a newer run r2 holds one now
        self.cfg.update(run="r2", message="m2")
        self.dead_claim()
        self.assertEqual(self.restart(), [])
        self.assertEqual(cloudturns.get_guard(self.tid)["run"], "r2")
        self.assertEqual(self._run_record("r1")["state"], "abandoning")
        self.assertEqual(self.abandon_request()[0], 409)            # the page's repeat for r1 cannot release r2 either
        self.assertEqual(cloudturns.get_guard(self.tid)["run"], "r2")

    def test_abandonment_preserves_user_hold_and_refuses_closed_or_proposed_work(self):
        self.dead_claim()
        for change in ({"status": "done"}, {"held": True}):
            self.thread.update(change)
            before = dict(self.thread)
            self.assertEqual(self.abandon_request()[0], 409)
            self.assertEqual(self.thread, before)
            for key in change:
                self.thread.pop(key)
        self.thread["hold"] = {"by": "user", "why": "wait for my decision", "at": "original", "stop": False}
        self.assertEqual(self.abandon_request()[0], 200)
        self.assertEqual(self.thread["hold"], {"by": "user", "why": "wait for my decision", "at": "original", "stop": True})

    def damaged_request(self, *, empty=False):
        self.dead_claim()
        record = cloudturns.get_guard(self.tid)
        self.legacy()
        self.thread["pid"] = record["watcher_pid"]
        self._corrupt_active_guard("" if empty else "{")
        return cloudturns.guard(self.tid)

    def recover_damage(self, *, empty=False):
        self.damaged_request(empty=empty)
        info = cloudturns.request_info(self.tid)
        self.assertTrue(info["damaged"])
        self.assertTrue(info["can_abandon"])
        self.assertEqual(self.abandon_request()[0], 409)  # a damaged guard needs its exact page snapshot
        self.assertTrue(cloudturns.has_guard(self.tid))
        self.assertEqual(self.abandon_request(version=info["version"])[0], 200)
        self.assertFalse(cloudturns.has_guard(self.tid))
        record = self._run_audit("r1")
        self.assertEqual(record["receipt_state"], "damaged-reconstructed-from-native-launch")
        self.assertEqual(record["remote_status"], "unknown")
        self.assertTrue(self.thread["hold"]["stop"])
        with self.assertRaises(FileExistsError):
            cloudturns.claim(self.cfg)

    def test_torn_guard_recovers_from_its_native_launch_and_dead_watcher(self):
        self.recover_damage()

    def test_empty_guard_recovers_from_its_native_launch_and_dead_watcher(self):
        self.recover_damage(empty=True)

    def test_damaged_guard_recovery_rejects_stale_snapshot_and_missing_provenance(self):
        self.damaged_request()
        info = cloudturns.request_info(self.tid)
        self._corrupt_active_guard("{changed")
        self.assertEqual(self.abandon_request(version=info["version"])[0], 409)
        self.thread.pop("runId")
        info = cloudturns.request_info(self.tid)
        self.assertFalse(info["can_abandon"])
        self.assertEqual(self.abandon_request(version=info["version"])[0], 409)
        self.assertTrue(cloudturns.has_guard(self.tid))

    def test_retention_compacts_old_messages_without_losing_replay_protection(self):
        path = cloudturns.claim(self.cfg)
        cloudturns.completed(path)
        th = hashlib.sha256(self.tid.encode()).hexdigest()
        with closing(sqlite3.connect(config.DATA / "board.db")) as con, con:
            con.execute("UPDATE runs SET updated_at='2020-01-01T00:00:00Z' WHERE thread_hash=?", (th,))
        self.assertGreaterEqual(cloudturns.compact(), 1)
        self.assertTrue(cloudturns.seen(path, "m1"))
        with self.assertRaises(FileExistsError):
            cloudturns.claim(self.cfg)

    def test_retention_compacts_released_guard_but_keeps_its_audit_and_retired_run(self):
        self.dead_claim()
        self.assertEqual(self.abandon_request()[0], 200)
        path = cloudturns.guard(self.tid)
        th = hashlib.sha256(self.tid.encode()).hexdigest()
        with closing(sqlite3.connect(config.DATA / "board.db")) as con, con:
            con.execute("UPDATE runs SET updated_at='2020-01-01T00:00:00Z' WHERE thread_hash=?", (th,))
        self.assertGreaterEqual(cloudturns.compact(), 1)
        self.assertTrue(cloudturns.retired(path, "r1"))
        self.assertTrue(cloudturns.seen(path, "m1"))
        self.legacy()
        self.assertEqual(cloudturns.reason(self.tid, self.thread), "")
        self.assertIn("blocked", cloudturns.reason(self.tid, self.thread, "m1"))
        audit = self._run_audit("r1")
        self.assertEqual(audit["by"], "user")
        self.assertEqual(audit["remote_status"], "unknown")
        self.assertTrue(audit["_compact"])

    def test_missing_or_replaced_compact_index_cannot_authorize_replay(self):
        path = cloudturns.guard(self.tid)
        db = cloudturns._index_file()
        fence = db.with_suffix(".required")
        db.parent.mkdir(parents=True, exist_ok=True)
        marker = cloudturns.collected(path, "m1")

        def write_fence(target, data):
            target.write_text(json.dumps(data), encoding="utf-8")

        con = SqliteBoardStore.open_cloud_receipt_index(db, fence, write_fence)
        try:
            SqliteBoardStore.put_cloud_receipts(con, [("message", marker.stem, '{"status":"completed"}')])
        finally:
            con.close()
        backup = db.with_suffix(".backup")
        db.rename(backup)
        try:
            self.assertTrue(cloudturns.seen(path, "m1"))
            with self.assertRaises(sqlite3.DatabaseError):
                cloudturns.compact()
            self.assertFalse(db.exists())
            db.write_bytes(b"")
            self.assertTrue(cloudturns.seen(path, "fresh-message"))
            with self.assertRaises(sqlite3.DatabaseError):
                cloudturns.compact()
        finally:
            db.unlink(missing_ok=True)
            backup.rename(db)
        cloudturns.compact()
        self.assertFalse(db.exists())
        self.assertFalse(fence.exists())
        self.assertTrue(cloudturns.seen(path, "m1"))
        self.assertFalse(cloudturns.seen(path, "fresh-message"))

    def test_retention_leaves_active_recent_malformed_and_unreleased_artifacts(self):
        path = cloudturns.claim(self.cfg)
        before = cloudturns.get_guard(self.tid)
        malformed = cloudturns.collected(path, "malformed")
        malformed.parent.mkdir(parents=True, exist_ok=True)
        malformed.write_text("{", encoding="utf-8")
        self.addCleanup(lambda: malformed.unlink(missing_ok=True))
        th = hashlib.sha256(self.tid.encode()).hexdigest()
        rh = hashlib.sha256(b"r-unreleased").hexdigest()
        with closing(sqlite3.connect(config.DATA / "board.db")) as con, con:
            con.execute(
                "INSERT INTO runs (id, thread_id, thread_hash, run_id, message_id, kind, state, provider, "
                "rev, created_at, updated_at, released_at, payload_json) "
                "VALUES (?, ?, ?, 'r-unreleased', '', 'run', 'abandoning', 'codex', 1, "
                "'2020-01-01T00:00:00Z', '2020-01-01T00:00:00Z', NULL, ?)",
                (f"run:{th}-{rh}", self.tid, th, json.dumps({"thread": self.tid, "run": "r-unreleased", "extra": "keep"})),
            )
            con.execute(
                "UPDATE runs SET updated_at='2020-01-01T00:00:00Z' WHERE thread_hash=? AND kind='guard' AND state='active'",
                (th,),
            )
        cloudturns.compact()
        self.assertEqual(cloudturns.get_guard(self.tid), before)
        self.assertTrue(malformed.exists())
        self.assertTrue(cloudturns.seen(path, "malformed"))
        unreleased = self._run_audit("r-unreleased")
        self.assertEqual(unreleased["extra"], "keep")
        self.assertNotIn("_compact", unreleased)

    def test_explicit_abandonment_archives_unknown_request_and_never_replays_it(self):
        self.dead_claim()
        self.msg["state"] = "queued"
        code, result = self.abandon_request()
        self.assertEqual(code, 200)
        self.assertEqual(result["remote_status"], "unknown")
        self.assertFalse(result["submitted"])
        self.assertTrue(self.thread["hold"]["stop"])
        self.assertEqual(self.msg["state"], "stopped")
        self.assertFalse(cloudturns.has_guard(self.tid))
        self.assertFalse((cloudturns.guard(self.tid) / "request.json").exists())
        audit = self._run_audit("r1")
        self.assertEqual((audit["by"], audit["remote_status"], audit["message"]), ("user", "unknown", "m1"))
        with self.assertRaises(FileExistsError):
            cloudturns.claim(self.cfg)
        self.assertIn("retired", cloudturns.reason(self.tid, self.thread, "m1"))
        self.assertEqual(self.thread["cloudSid"], "remote")
        decisions = store.DECISIONS_LOG.read_text(encoding="utf-8")
        self.assertIn('"decision": "cloud-request-abandoned"', decisions)

    def test_empty_provider_falls_back_to_codex_and_blocks_run_admission(self):
        cloudturns.claim(self.cfg)
        for provider in ("", None):
            with self.subTest(provider=provider):
                self.thread["cloudProvider"] = provider
                self.assertIn("unresolved", cloudturns.reason(self.tid, self.thread))
                with mock.patch.object(codex_cloud, "missing", side_effect=AssertionError("must block before probing")):
                    with self.assertRaisesRegex(RuntimeError, "unresolved"):
                        codex_cloud.plan_run(RunContext(self.tid, self.thread, self.msg, "r2", "new text"))
                with mock.patch.object(runs, "spawn", side_effect=AssertionError("must not submit")), \
                        mock.patch.object(store, "save_and_push"):
                    runs.start_run(self.tid, self.msg)
                self.assertEqual(self.msg["state"], "queued")
                self.assertFalse(limits.retry_run(self.tid, self.thread, self.msg, "retry"))
                self.assertNotIn("limit", self.thread)

    def test_empty_provider_keeps_legacy_uncertain_submission_blocked(self):
        self.legacy()
        self.msg.update(state="failed", answer="Check Cloud thread remote-1 (message message-1) before retrying submission")
        for provider in ("", None):
            with self.subTest(provider=provider):
                self.thread["cloudProvider"] = provider
                self.assertIn("unresolved", cloudturns.reason(self.tid, self.thread))
                self.assertFalse(limits.retry_run(self.tid, self.thread, self.msg, "retry"))

    def test_explicit_other_provider_still_overrides_the_local_engine(self):
        cloudturns.claim(self.cfg)
        self.thread["cloudProvider"] = "claude"
        self.assertEqual(cloudturns.reason(self.tid, self.thread), "")

    def test_existing_active_turn_retains_guard_and_never_resubmits(self):
        code, _ = self.child("print('Error: remote thread already has an active turn', file=sys.stderr)\nraise SystemExit(1)\n")
        self.assertEqual(code, 1)
        self.assertIn("unresolved", cloudturns.reason(self.tid, self.thread))
        self.assertEqual(cloudturns.get_guard(self.tid)["status"], "refused-active")
        self.assertFalse((cloudturns.guard(self.tid) / "request.json").exists())
        with mock.patch.object(relay.subprocess, "Popen", side_effect=AssertionError("duplicate submission")), \
                mock.patch.object(relay, "emit"):
            self.assertEqual(relay.run({**self.cfg, "run": "r2", "message": "m2"}), 1)
        self.assertEqual(cloudturns.get_guard(self.tid)["message"], "m1")

    def test_uncertain_acknowledgement_keeps_exact_remote_receipt(self):
        reason = "Check Cloud thread remote-123 (message message-456) before retrying submission"
        self.child(f"print(json.dumps({{'type':'error','message':{reason!r}}}))\nraise SystemExit(1)\n")
        receipt = cloudturns.get_guard(self.tid)
        self.assertEqual((receipt["session"], receipt["client_message"], receipt["run"]), ("remote-123", "message-456", "r1"))
        self.assertEqual((receipt["model"], receipt["environment"]), ("saved-model", "saved-env"))
        self.assertFalse(limits.retry_run(self.tid, self.thread, self.msg, reason))
        self.assertNotIn("limit", self.thread)

    def test_matching_native_stream_collects_one_result_then_allows_next_turn(self):
        code, events = self.child("""for event in [
{'type':'thread.started','thread_id':'remote'},
{'type':'turn.started'},
{'type':'item.completed','item':{'type':'agent_message','text':'one final result'}},
{'type':'turn.completed','usage':{}}]:
 print(json.dumps(event), flush=True)
""")
        self.assertEqual(code, 0)
        self.assertEqual([e['item']['text'] for e in events if 'item' in e], ['one final result'])
        self.assertFalse(any(e.get("is_error") for e in events))
        self.assertFalse(cloudturns.has_guard(self.tid))
        self.assertEqual(sum(e['type'] == 'board.finished' for e in events), 1)
        with self.assertRaises(FileExistsError):
            cloudturns.claim({**self.cfg, "run": "duplicate"})
        self.assertIn("already collected", cloudturns.reason(self.tid, self.thread, "m1"))
        path = cloudturns.claim({**self.cfg, "run": "r2", "message": "m2"})
        self.assertEqual(cloudturns.get_guard(path)["message"], "m2")
        self.assertFalse((path / "request.json").exists())

    def test_another_thread_cannot_supply_a_result_or_release_admission(self):
        code, events = self.child("print(json.dumps({'type':'thread.started','thread_id':'another-thread'}))\n"
                             "print(json.dumps({'type':'turn.completed','usage':{}}))\n")
        self.assertEqual(code, 1)
        self.assertFalse(any(e["type"] == "turn.completed" for e in events))
        self.assertTrue(cloudturns.has_guard(self.tid))
        record = cloudturns.get_guard(self.tid)
        self.assertEqual(record["session"], "remote")

    def test_watcher_death_with_partial_output_is_failed_and_never_retried(self):
        cloudturns.claim(self.cfg)
        self.thread.update(run="running", title="repair", status="working")
        self.msg.update(state="running", at=store.now())
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": "plausible partial answer"}}]
        with mock.patch.object(runs, "tail", return_value=iter(json.dumps(e) for e in events)), \
                mock.patch.object(store, "save_and_push"), \
                mock.patch.object(runs.continuity, "classify", side_effect=AssertionError("unknown remote status")), \
                mock.patch.object(runs.continuity, "from_log", side_effect=AssertionError("unknown remote status")), \
                mock.patch.object(runs.summaries, "summarize_then_settle", side_effect=AssertionError("not an answer")):
            runs.read_run(self.tid, self.msg, 0, self.folder / "run.jsonl")
        self.assertEqual(self.msg["state"], "failed")
        self.assertIn("unresolved", self.msg["answer"])
        self.assertNotIn("autoContinue", self.thread)
        self.assertNotIn("limit", self.thread)
        self.assertFalse(any(o.get("label") == "continue" for o in self.thread["options"]))
        with mock.patch.object(runs, "_enqueue", side_effect=AssertionError("no retry")):
            runs.auto_continue(self.tid, "m1", 1)

    def test_expired_retry_cannot_erase_legacy_uncertain_receipt(self):
        self.legacy()
        text = "Check Cloud thread remote-1 (message message-1) before retrying submission"
        self.msg.update(state="failed", answer=text)
        self.thread["limit"] = {"until": "2000-01-01T00:00:00", "msg": "m1", "what": "run"}
        with mock.patch.object(runs, "start_run", side_effect=AssertionError("must wait")):
            self.assertEqual(limits.resume_due(), [])
        self.assertEqual(self.msg["answer"], text)
        self.assertEqual(self.msg["state"], "failed")
        self.assertNotIn("limit", self.thread)

    def test_eof_and_unknown_errors_never_release_admission(self):
        for body in ("", "print(json.dumps({'type':'error','message':'unknown status'}))\n"):
            with self.subTest(body=body):
                self._clear_active_guard()
                code, events = self.child(body)
                self.assertEqual(code, 1)
                self.assertTrue(cloudturns.has_guard(self.tid))
                self.assertFalse(any(e['type'] == 'board.finished' for e in events))

    def test_crash_before_ack_and_competing_relays_admit_only_once(self):
        def claim(_):
            try:
                cloudturns.claim(self.cfg)
                return True
            except FileExistsError:
                return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(claim, range(16))), 1)
        with mock.patch.object(runs, "spawn", side_effect=AssertionError("must wait")), \
                mock.patch.object(store, "save_and_push"):
            runs.start_run(self.tid, self.msg)
        self.assertEqual(self.msg["state"], "queued")
        self.assertIn("unresolved", self.thread["needs"])

    def test_completion_between_archive_check_and_claim_cannot_reexecute_a_message(self):
        path = cloudturns.claim(self.cfg)
        cloudturns.completed(path)
        with self.assertRaises(FileExistsError):
            cloudturns.claim({**self.cfg, "run": "duplicate"})
        self.assertFalse(cloudturns.has_guard(self.tid))
        self.assertTrue(cloudturns.seen(path, "m1"))

    def test_block_survives_model_environment_changes_and_plan_retries(self):
        cloudturns.claim(self.cfg)
        self.thread.update(cloudPick="other-model", cloudEnv="other-env")
        with mock.patch.object(codex_cloud, "missing", side_effect=AssertionError("must block before probing")):
            with self.assertRaisesRegex(RuntimeError, "unresolved"):
                codex_cloud.plan_run(RunContext(self.tid, self.thread, self.msg, "r2", "new text"))
        self.assertEqual(self.thread["cloudSid"], "remote")

    def test_historical_local_disconnect_does_not_block_a_healthy_cloud_session(self):
        self.msg.update(state="failed", brokeOff=True)
        self.assertEqual(cloudturns.reason(self.tid, self.thread), "")

    def test_a_successful_report_quoting_an_error_is_not_a_provider_failure(self):
        self.msg.update(state="answered", answer="Fixed: remote thread already has an active turn")
        self.assertEqual(cloudturns.reason(self.tid, self.thread), "")

    def test_stderr_uncertain_submit_diagnostic_is_retained(self):
        self.child("print('Check Cloud thread remote-123 (message message-456) before retrying submission', file=sys.stderr)\n"
                   "raise SystemExit(1)\n")
        record = cloudturns.get_guard(self.tid)
        self.assertEqual((record["session"], record["client_message"]), ("remote-123", "message-456"))

    def test_stop_after_submission_keeps_remote_status_unknown(self):
        code, events = self.child(f"print(json.dumps({{'type':'turn.started'}}),flush=True)\n"
                                  f"open({self.cfg['stop_file']!r}, 'w').close()\n"
                                  "import time\ntime.sleep(10)\n")
        self.assertEqual(code, 0)
        self.assertTrue(cloudturns.has_guard(self.tid))
        stopped = [e for e in events if e['type'] == 'board.cloud-stopped']
        self.assertEqual(len(stopped), 1)
        self.assertFalse(stopped[0]["remote_cancel_confirmed"])
        self.assertFalse(any(e['type'] == 'board.finished' for e in events))

    def test_prelaunch_stop_does_not_claim_or_submit(self):
        pathlib.Path(self.cfg["stop_file"]).touch()
        with mock.patch.object(relay.subprocess, "Popen", side_effect=AssertionError("stopped")), mock.patch.object(relay, "emit"):
            self.assertEqual(relay.run(self.cfg), 0)
        self.assertFalse(cloudturns.has_guard(self.tid))

    def test_legacy_errors_and_disconnected_watchers_block_without_live_queries(self):
        self.legacy()
        for facts in ({"answer": "remote thread already has an active turn"},
                      {"answer": "Check Cloud thread remote-1 (message message-1) before retrying submission"},
                      {"remoteCancelConfirmed": False}, {"brokeOff": True}, {"stalled": 10}):
            with self.subTest(facts=facts):
                self.msg.clear()
                self.msg.update(id="m1", thread=self.tid, state="failed", launchSkills=[], **facts)
                self.assertIn("unresolved", cloudturns.reason(self.tid, self.thread))
                self.assertFalse(limits.retry_run(self.tid, self.thread, self.msg, "retry"))

    def test_held_closed_and_done_threads_stay_unchanged(self):
        for change in ({"hold": {"stop": True}}, {"status": "done"}):
            with self.subTest(change=change):
                self.thread.update(change)
                before = dict(self.thread)
                with mock.patch.object(runs, "spawn", side_effect=AssertionError("must not launch")):
                    runs.start_run(self.tid, self.msg)
                self.assertEqual(self.thread, before)
                self.assertEqual(self.msg["state"], "queued")
                for key in change:
                    self.thread.pop(key)

    def test_observe_retires_guard_even_after_thread_run_id_advances(self):
        self.dead_claim()
        path = cloudturns.guard(self.tid)
        cloudturns.receipt(path, turn="original")
        self.thread["runId"] = "newer-run"
        result = {"session": "remote", "history": [
            {"turn": {"id": "original", "status": "completed"}, "items": [
                {"turnId": "original", "item": {"type": "agentMessage", "phase": "final_answer", "text": "finished"}}]}]}
        with mock.patch.object(cloudobserve, "read", return_value=json.dumps(result)):
            cloudobserve.observe(self.tid, "client")
        self.assertEqual(self.msg["answer"], "finished")
        self.assertFalse(cloudturns.has_guard(path))

    def test_reconcile_collected_leaves_new_claim_intact_during_history_read(self):
        self.dead_claim()
        path = cloudturns.guard(self.tid)
        cloudturns.receipt(path, turn="original")
        cloudturns.completed(path)
        self.thread.update(runId="r1", needs=cloudturns.WAIT)
        before = dict(self.thread), dict(self.msg)

        def read_with_claim(*args):
            # A second relay acquires the SQLite guard while history is in flight.
            self.cfg.update(run="r2", message="m2")
            self.dead_claim()
            return json.dumps({"session": "remote", "history": [
                {"turn": {"id": "original", "status": "completed"}, "items": [
                    {"turnId": "original", "item": {"type": "agentMessage", "phase": "final_answer", "text": "old result"}}]}]})

        with mock.patch.object(cloudobserve, "read", side_effect=read_with_claim):
            self.assertFalse(cloudobserve._reconcile_collected(self.tid, "client"))
        self.assertEqual(cloudturns.get_guard(path)["run"], "r2")
        self.assertEqual((self.thread, self.msg), before)

    def test_collected_reference_persists_ownership_check_without_merge_request(self):
        self.dead_claim()
        path = cloudturns.guard(self.tid)
        cloudturns.receipt(path, turn="original")
        cloudturns.completed(path)
        result = {"session": "remote", "history": [
            {"turn": {"id": "original", "status": "completed"}, "items": [
                {"turnId": "original", "item": {"type": "agentMessage", "phase": "final_answer",
                 "text": "See https://github.com/example/project/pull/42"}}]}]}
        with mock.patch.object(cloudobserve, "read", return_value=json.dumps(result)), \
                mock.patch.object(cloudobserve.cloudmerge, "_attribute_references"):
            self.assertTrue(cloudobserve._reconcile_collected(self.tid, "client"))
        saved = store.board_store().read_state()["messages"][0]
        self.assertTrue(saved["ownershipChecked"])
        self.assertNotIn("mergeAsked", saved)

    def test_reconcile_collected_recovers_queued_message_and_clears_stale_needs(self):
        self.dead_claim()
        path = cloudturns.guard(self.tid)
        cloudturns.receipt(path, turn="original")
        cloudturns.completed(path)
        self.thread.update(runId="r1", needs="Cloud request already collected/retired or replay history unavailable: submission blocked.")
        result = {"session": "remote", "history": [
            {"turn": {"id": "original", "status": "completed"}, "items": [
                {"turnId": "original", "item": {"type": "agentMessage", "phase": "final_answer", "text": "DONE: synced\nLEFT: nothing\nNEEDS YOU: none\nGOAL REACHED: yes"}}]}]}
        handle = cloudobserve.cloudmerge.handle

        def check_durable(tid, msg):
            saved = store.board_store().read_state()["messages"]
            self.assertEqual(next(m for m in saved if m["id"] == msg["id"])["answer"], msg["answer"])
            return handle(tid, msg)

        with mock.patch.object(store, "background", True), \
                mock.patch.object(cloudobserve, "read", return_value=json.dumps(result)), \
                mock.patch.object(cloudobserve.cloudmerge, "handle", side_effect=check_durable) as handled:
            changed = cloudobserve._reconcile_collected(self.tid, "client")
        self.assertTrue(changed)
        handled.assert_called_once_with(self.tid, self.msg)
        self.assertEqual(self.msg["state"], "answered")
        self.assertIn("DONE: synced", self.msg["answer"])
        self.assertIn(self.thread["needs"], ("", "none"))

        # Stale needs without any blocked queued message is also cleared cleanly.
        self.msg["state"] = "answered"
        self.thread["needs"] = cloudturns.WAIT
        self.assertTrue(cloudobserve._reconcile_collected(self.tid, "client"))
        self.assertEqual(self.thread["needs"], "")

    def test_fuzzy_prompt_match_collects_when_client_id_is_missing_from_history(self):
        self.dead_claim()
        path = cloudturns.guard(self.tid)
        cloudturns.receipt(path, client_message="cli-missing")
        self.msg.update(text="Fix broken CSS alignment in mobile navigation bar", ref="abcd2345")
        self.thread["runId"] = "r1"
        result = {"session": "remote", "history": [
            {"turn": {"id": "turn-other", "status": "completed"}, "items": [
                {"turnId": "turn-other", "item": {"type": "userMessage", "text": "Unrelated task prompt"}},
                {"turnId": "turn-other", "item": {"type": "agentMessage", "phase": "final_answer", "text": "wrong answer"}}]},
            {"turn": {"id": "turn-match", "status": "completed"}, "items": [
                {"turnId": "turn-match", "item": {"type": "userMessage", "text": "You work on branch fix/nav.\n\nFix broken CSS alignment in mobile navigation bar\n\n(message abcd2345: begin your reply)"}},
                {"turnId": "turn-match", "item": {"type": "agentMessage", "phase": "final_answer", "text": "DONE: fixed mobile nav\nLEFT: none\nNEEDS YOU: none\nGOAL REACHED: yes"}}]},
        ]}
        script = self.folder / "observe_cli.py"
        script.write_text(
            "import json\n"
            f"print(json.dumps({json.dumps(result)}))\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            shim = self.folder / "observe_cli.cmd"
            shim.write_text(f'@"{sys.executable}" -I "{script}" %*\r\n', encoding="utf-8")
        else:
            shim = self.folder / "observe_cli"
            shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{script}" "$@"\n', encoding="utf-8")
            shim.chmod(0o755)
        cloudobserve.observe(self.tid, str(shim))
        self.assertEqual(self.msg["state"], "answered")
        self.assertIn("DONE: fixed mobile nav", self.msg["answer"])
        self.assertFalse(cloudturns.has_guard(path))

    def test_collected_answer_triggers_summary(self):
        self.dead_claim()
        path = cloudturns.guard(self.tid)
        cloudturns.receipt(path, client_message="cli-sum-1")
        self.msg.update(text="Check status", ref="sum12345")
        self.thread["runId"] = "r1"
        result = {"session": "remote", "history": [
            {"turn": {"id": "turn-sum", "status": "completed"}, "items": [
                {"turnId": "turn-sum", "item": {"type": "userMessage", "text": "Check status\n\n(message sum12345: begin your reply)"}},
                {"turnId": "turn-sum", "item": {"type": "agentMessage", "phase": "final_answer", "text": "DONE: checked\nLEFT: none\nNEEDS YOU: none\nGOAL REACHED: yes"}}]},
        ]}
        script = self.folder / "observe_sum_cli.py"
        script.write_text(f"import json\nprint(json.dumps({json.dumps(result)}))\n", encoding="utf-8")
        if os.name == "nt":
            shim = self.folder / "observe_sum_cli.cmd"
            shim.write_text(f'@"{sys.executable}" -I "{script}" %*\r\n', encoding="utf-8")
        else:
            shim = self.folder / "observe_sum_cli"
            shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{script}" "$@"\n', encoding="utf-8")
            shim.chmod(0o755)
        self.mock_summarize.reset_mock()
        cloudobserve.observe(self.tid, str(shim))
        for _ in range(50):
            if self.mock_summarize.called:
                break
            import time
            time.sleep(0.02)
        self.assertTrue(self.msg.get("summarizing"))
        self.mock_summarize.assert_called_once_with(self.msg)

    def test_keep_orch_buttons_on_finished_message_never_blocks_cloudobserve_flush(self):
        from board import db as board_db
        with tempfile.TemporaryDirectory(dir=TEMP.name) as db_dir:
            db_path = pathlib.Path(db_dir) / "board.db"
            repo = board_db.SqliteBoardStore(db_path)
            orch_thread = {"id": "ORCH", "title": "orchestrator", "status": "need", "run": "idle",
                           "options": [{"label": "T1: merge", "text": "Send T1: merge"}]}
            orch_msg = {"id": "orch01", "thread": "ORCH", "state": "answered",
                        "answeredAt": "2026-12-16T14:00:00Z", "answer": "Ready.", "summary": "Ready."}
            snap = {"threads": {"ORCH": orch_thread}, "messages": [orch_msg], "permissions": []}
            repo.write_state(snap)
            # Mutate ORCH options after completion (as store.keep_orch_buttons() does).
            old_threads = dict(store.state.get("threads") or {})
            old_msgs = list(store.state.get("messages") or [])
            try:
                store.state["threads"] = {"ORCH": orch_thread}
                store.state["messages"] = [orch_msg]
                store.keep_orch_buttons()
                self.assertEqual(orch_msg["options"], orch_thread["options"])
                repo.write_state({"threads": store.state["threads"], "messages": store.state["messages"], "permissions": []})
            finally:
                store.state["threads"] = old_threads
                store.state["messages"] = old_msgs


if __name__ == "__main__":
    unittest.main()

"""Synthetic native events exercise admission, result collection and uncertain acknowledgement on disk."""
import concurrent.futures
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

TEMP = tempfile.TemporaryDirectory(prefix="board-reconnect-")
os.environ["BOARD_DATA"] = str(pathlib.Path(TEMP.name) / "data")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import cloudturns, limits, runs, store
from board.engines import codex_cloud
from board.engines.base import RunContext
import codex_cloud_runner as relay


class Reconnect(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TEMP.name)
        self.addCleanup(self.temp.cleanup)
        self.folder = pathlib.Path(self.temp.name)
        self.tid = self.folder.name
        self.thread = {"id": self.tid, "cloud": True, "engine": "codex", "cloudProvider": "codex",
                       "cloudSid": "remote", "cloudModel": "saved-model", "cloudPick": "saved-model",
                       "cloudEnv": "saved-env", "cloudSessionEnv": "saved-env", "cwd": str(self.folder), "run": "idle"}
        self.msg = {"id": "m1", "thread": self.tid, "state": "queued", "text": "work"}
        store.state["threads"], store.state["messages"] = {self.tid: self.thread}, [self.msg]
        self.cfg = {"codex": "unused", "cwd": str(self.folder), "session": "remote", "model": "saved-model",
                    "environment": "saved-env", "text": "work", "stop_file": str(self.folder / "stop"),
                    "request_guard": str(cloudturns.guard(self.tid)), "thread": self.tid, "message": "m1", "run": "r1"}
        self.addCleanup(lambda: shutil.rmtree(cloudturns.guard(self.tid), ignore_errors=True))

    def child(self, body):
        script = self.folder / "provider.py"
        script.write_text("import json, sys\nsys.stdin.read()\n" + body, encoding="utf-8")
        events = []
        with mock.patch.object(relay, "arguments", return_value=[sys.executable, "-I", str(script)]), \
                mock.patch.object(relay, "emit", events.append):
            code = relay.run(self.cfg)
        return code, events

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
        with mock.patch.object(relay.subprocess, "Popen", side_effect=AssertionError("duplicate submission")), \
                mock.patch.object(relay, "emit"):
            self.assertEqual(relay.run({**self.cfg, "run": "r2", "message": "m2"}), 1)
        self.assertEqual(json.loads((cloudturns.guard(self.tid) / "request.json").read_text())["message"], "m1")

    def test_uncertain_acknowledgement_keeps_exact_remote_receipt(self):
        reason = "Check Cloud thread remote-123 (message message-456) before retrying submission"
        self.child(f"print(json.dumps({{'type':'error','message':{reason!r}}}))\nraise SystemExit(1)\n")
        receipt = json.loads((cloudturns.guard(self.tid) / "request.json").read_text())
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
        self.assertFalse(cloudturns.guard(self.tid).exists())
        self.assertEqual(sum(e['type'] == 'board.finished' for e in events), 1)
        with self.assertRaises(FileExistsError):
            cloudturns.claim({**self.cfg, "run": "duplicate"})
        self.assertIn("already collected", cloudturns.reason(self.tid, self.thread, "m1"))
        path = cloudturns.claim({**self.cfg, "run": "r2", "message": "m2"})
        self.assertEqual(json.loads((path / "request.json").read_text())["message"], "m2")

    def test_another_thread_cannot_supply_a_result_or_release_admission(self):
        code, events = self.child("print(json.dumps({'type':'thread.started','thread_id':'another-thread'}))\n"
                             "print(json.dumps({'type':'turn.completed','usage':{}}))\n")
        self.assertEqual(code, 1)
        self.assertFalse(any(e["type"] == "turn.completed" for e in events))
        self.assertTrue(cloudturns.guard(self.tid).exists())
        record = json.loads((cloudturns.guard(self.tid) / "request.json").read_text())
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
                path = cloudturns.guard(self.tid)
                if path.exists():
                    (path / "request.json").unlink()
                    path.rmdir()
                code, events = self.child(body)
                self.assertEqual(code, 1)
                self.assertTrue(path.exists())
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
        mkdir = pathlib.Path.mkdir
        def completing_mkdir(directory, *args, **kwargs):
            if directory == path:
                cloudturns.completed(path)
            return mkdir(directory, *args, **kwargs)
        with mock.patch.object(pathlib.Path, "mkdir", completing_mkdir):
            with self.assertRaises(FileExistsError):
                cloudturns.claim({**self.cfg, "run": "duplicate"})
        self.assertFalse(path.exists())
        self.assertTrue(cloudturns.collected(path, "m1").exists())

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
        record = json.loads((cloudturns.guard(self.tid) / "request.json").read_text())
        self.assertEqual((record["session"], record["client_message"]), ("remote-123", "message-456"))

    def test_stop_after_submission_keeps_remote_status_unknown(self):
        code, events = self.child(f"print(json.dumps({{'type':'turn.started'}}),flush=True)\n"
                                  f"open({self.cfg['stop_file']!r}, 'w').close()\n"
                                  "import time\ntime.sleep(10)\n")
        self.assertEqual(code, 0)
        self.assertTrue(cloudturns.guard(self.tid).exists())
        stopped = [e for e in events if e['type'] == 'board.cloud-stopped']
        self.assertEqual(len(stopped), 1)
        self.assertFalse(stopped[0]["remote_cancel_confirmed"])
        self.assertFalse(any(e['type'] == 'board.finished' for e in events))

    def test_prelaunch_stop_does_not_claim_or_submit(self):
        pathlib.Path(self.cfg["stop_file"]).touch()
        with mock.patch.object(relay.subprocess, "Popen", side_effect=AssertionError("stopped")), mock.patch.object(relay, "emit"):
            self.assertEqual(relay.run(self.cfg), 0)
        self.assertFalse(cloudturns.guard(self.tid).exists())

    def test_legacy_errors_and_disconnected_watchers_block_without_live_queries(self):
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


if __name__ == "__main__":
    unittest.main()

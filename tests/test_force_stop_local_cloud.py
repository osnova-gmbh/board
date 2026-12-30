"""Forceful local + cloud stop reliability, zero zombie auto-resume, legacy `held` / `heldAsk`
migration, and `stops.py` blocker unification (strictly WITHOUT 24h auto-expiry timers).
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-force-stop-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import (
    app,
    cloudobserve,
    cloudturns,
    config,
    db,
    holds,
    limits,
    runs,
    stops,
    store,
    threadcontrol,
    web,
)

assert config.DATA == TMP / "data", "tests must never touch the real data folder"

NOW = 1797206400  # 2026-12-14T00:00:00Z
PAST = "2026-12-13T00:00:00Z"


class ForcefulLocalStopTests(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        self.started: list[tuple[str, dict]] = []
        self.orig_start = runs.start_run
        runs.start_run = lambda tid, msg: self.started.append((tid, msg))
        self.addCleanup(self._cleanup)
        self.procs_to_clean: list[subprocess.Popen] = []

    def _cleanup(self):
        runs.start_run = self.orig_start
        for p in self.procs_to_clean:
            try:
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=5)
            except OSError:
                pass
        store.procs.clear()

    def _spawn_sleeper(self) -> subprocess.Popen:
        p = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.procs_to_clean.append(p)
        return p

    def test_force_stop_kills_real_local_process_and_transitions_immediately_with_zero_zombie_resume(self):
        proc = self._spawn_sleeper()
        self.assertIsNone(proc.poll())
        stop_file = TMP / "local-stop"
        store.state["threads"]["T1"] = {
            "id": "T1", "title": "local worker", "cwd": str(TMP), "driver": "board",
            "status": "working", "run": "running", "runId": "r-local-1",
            "pid": proc.pid, "runner": True, "stopFile": str(stop_file),
            # Seed every possible zombie auto-resume / retry / recovery field
            "autoContinue": {"due": PAST, "msg": "m1", "n": 1},
            "cutOff": "m1",
            "limit": {"until": PAST, "msg": "m1", "what": "retry", "rest": "retry"},
            "retry": {"scope": "run", "count": 1, "nextTry": PAST},
            "redecideAtStart": True,
            "deciding": True,
            "slotWait": True,
        }
        store.state["messages"] = [
            {"id": "m1", "thread": "T1", "state": "running", "text": "run task", "at": PAST},
            {"id": "m2", "thread": "T1", "state": "queued", "by_orch": True, "text": "auto follow-up", "at": PAST},
        ]
        store.procs["T1"] = proc

        res = threadcontrol.stop_one("T1", "stopped by you", "user", force=True)
        self.assertTrue(res["stopped"])
        self.assertEqual(res["dropped"], 1)

        # Real process was killed immediately
        proc.wait(timeout=10)
        self.assertIsNotNone(proc.poll())

        # Immediate state transition + zero lingering retry/recovery loops
        t = store.state["threads"]["T1"]
        self.assertEqual(t["run"], "idle")
        self.assertEqual(t["status"], "need")
        self.assertNotIn("T1", store.procs)
        self.assertEqual(store.state["messages"][0]["state"], "stopped")
        self.assertEqual(store.state["messages"][0]["stoppedBy"], "user")
        self.assertEqual(store.state["messages"][1]["state"], "deleted")
        for cleared in ("autoContinue", "cutOff", "limit", "retry", "redecideAtStart", "deciding", "slotWait"):
            self.assertNotIn(cleared, t)
        self.assertTrue((t.get("hold") or {}).get("stop"))

        # Zero zombie auto-resume across every recovery loop
        self.assertEqual(runs.auto_continue_due(), [])
        self.assertEqual(limits.resume_due(), [])
        self.assertEqual(app.continue_cut_off(), [])
        self.assertEqual(runs.sweep_queue(), [])
        app.reconcile_startup_state(store.state, set())
        self.assertNotIn("cutOff", t)
        self.assertEqual(self.started, [])

    def test_stop_file_fallback_kills_even_when_pid_started_is_none(self):
        stop_file = TMP / "soft-stop"
        store.state["threads"]["T2"] = {
            "id": "T2", "title": "steerable", "cwd": str(TMP), "driver": "board",
            "status": "working", "run": "running", "runner": True,
            "stopFile": str(stop_file), "pidStarted": None,
        }
        store.state["messages"] = [
            {"id": "m1", "thread": "T2", "state": "running", "text": "work", "at": PAST},
        ]
        proc = store.procs["T2"] = SimpleNamespace(pid=99999)
        with mock.patch.object(runs.threading, "Timer") as timer_cls, mock.patch.object(runs, "kill_tree") as kill:
            runs.stop_run("T2")
            self.assertTrue(stop_file.exists())
            timer_cb = timer_cls.call_args.args[1]
            timer_cb()
            kill.assert_called_once_with(proc)
        self.assertEqual(store.state["threads"]["T2"]["run"], "idle")
        self.assertNotIn("T2", store.procs)


class ForcefulCloudStopTests(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        store.procs.clear()
        self.started: list[tuple[str, dict]] = []
        self.orig_start = runs.start_run
        runs.start_run = lambda tid, msg: self.started.append((tid, msg))
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        runs.start_run = self.orig_start
        store.procs.clear()

    def test_codex_cloud_stop_marks_guard_cancelled_and_blocks_silent_observer_or_restart(self):
        tid = "T_CODEX_CLOUD"
        run_id = "run-codex-stop-1"
        guard_path = cloudturns.guard(tid)
        cloudturns.claim({
            "request_guard": str(guard_path),
            "thread": tid,
            "message": "m-codex-1",
            "run": run_id,
            "session": "sess-codex-1",
            "model": "gpt-5",
            "environment": "env-1",
        })
        store.state["threads"][tid] = {
            "id": tid, "title": "codex cloud work", "cwd": str(TMP), "driver": "board",
            "status": "working", "run": "running", "runId": run_id,
            "cloud": True, "cloudProvider": "codex", "engine": "codex", "cloudSid": "sess-codex-1",
            "autoContinue": {"due": PAST, "msg": "m-codex-1", "n": 1},
            "cutOff": "m-codex-1",
            "limit": {"until": PAST, "msg": "m-codex-1", "what": "retry", "rest": "retry"},
            "observingCloud": True,
            "cloudObservedPending": "m-codex-1",
        }
        store.state["messages"] = [
            {"id": "m-codex-1", "thread": tid, "state": "running", "text": "cloud task", "at": PAST},
            {"id": "m-codex-2", "thread": tid, "state": "queued", "by_orch": True, "text": "next step", "at": PAST},
        ]
        proc = store.procs[tid] = SimpleNamespace(pid=77777)

        with mock.patch.object(runs, "kill_tree") as kill:
            res = threadcontrol.stop_one(tid, "stopped by you", "user", force=True)
            kill.assert_called_once_with(proc)

        self.assertTrue(res["stopped"])
        t = store.state["threads"][tid]
        self.assertEqual(t["run"], "idle")
        self.assertEqual(t["status"], "need")
        self.assertTrue(t["hold"]["stop"])
        self.assertEqual(t["cloudCancel"]["provider"], "codex")
        self.assertEqual(t["cloudCancel"]["by"], "user")
        self.assertTrue(store.state["messages"][0]["remoteCancelRequested"])
        self.assertEqual(store.state["messages"][0]["stoppedBy"], "user")

        # Active guard in SQLite records durable remote cancellation
        active_guard = cloudturns.get_guard(guard_path)
        self.assertIsNotNone(active_guard)
        assert active_guard is not None
        self.assertTrue(active_guard.get("cancel_requested"))
        self.assertEqual(active_guard.get("cancelled_by"), "user")

        # Observer & restart recovery loops NEVER silently restart or collect over user stop
        with mock.patch.object(cloudobserve, "read") as fake_read:
            cloudobserve.observe(tid, "fake-exe")
            fake_read.assert_not_called()
        self.assertFalse(cloudobserve._reconcile_collected(tid, "fake-exe"))
        self.assertEqual(app.continue_cut_off(), [])
        self.assertEqual(runs.auto_continue_due(), [])
        self.assertEqual(limits.resume_due(), [])
        self.assertEqual(runs.sweep_queue(), [])
        app.reconcile_startup_state(store.state, set())
        self.assertNotIn("cutOff", t)
        self.assertEqual(self.started, [])

        # Lifting the hold explicitly later clears cloudCancel so user can resume cleanly
        holds.lift(t, "user")
        self.assertNotIn("cloudCancel", t)

    def test_claude_and_antigravity_cloud_stop_clears_loops_and_signals_cancel(self):
        for tid, provider, sid in (
            ("T_CLAUDE_CLOUD", "claude", "session_01STOPTEST"),
            ("T_AGY_CLOUD", "antigravity", "agy-sess-1"),
        ):
            with self.subTest(provider=provider):
                store.state["threads"][tid] = {
                    "id": tid, "title": f"{provider} cloud", "cwd": str(TMP), "driver": "board",
                    "status": "working", "run": "running", "runId": f"run-{provider}",
                    "cloud": True, "cloudProvider": provider, "engine": provider, "cloudSid": sid,
                    "autoContinue": {"due": PAST, "msg": f"m-{provider}", "n": 1},
                    "cutOff": f"m-{provider}",
                    "limit": {"until": PAST, "msg": f"m-{provider}", "what": "retry", "rest": "retry"},
                }
                store.state["messages"] = [
                    {"id": f"m-{provider}", "thread": tid, "state": "running", "text": "work", "at": PAST},
                ]
                proc = store.procs[tid] = SimpleNamespace(pid=88888)
                with mock.patch.object(runs, "kill_tree") as kill, \
                        mock.patch.object(runs.cloudend, "start_send") as send_stop:
                    threadcontrol.stop_one(tid, "stopped by you", "user", force=True)
                    kill.assert_called_once_with(proc)
                    if provider == "claude":
                        send_stop.assert_called_once_with(tid, sid, "user")
                    else:
                        send_stop.assert_not_called()
                t = store.state["threads"][tid]
                self.assertEqual(t["run"], "idle")
                self.assertEqual(t["cloudCancel"]["provider"], provider)
                self.assertNotIn("autoContinue", t)
                self.assertNotIn("cutOff", t)
                self.assertNotIn("limit", t)
                self.assertEqual(app.continue_cut_off(), [])
                self.assertEqual(runs.sweep_queue(), [])
                self.assertEqual(self.started, [])


class LegacyHeldMigrationAndStopsUnificationTests(unittest.TestCase):
    def test_normalize_migrates_legacy_held_and_heldAsk_without_touching_worktree_pending(self):
        raw = {
            "threads": {
                "T_PROP": {
                    "id": "T_PROP", "status": "need", "needs": "agent proposed this",
                    "held": True, "updated": PAST,
                },
                "T_FALSE": {
                    "id": "T_FALSE", "status": "need", "held": False,
                },
                "T_ASK": {
                    "id": "T_ASK", "status": "need",
                    "heldAsk": {"q": "Deploy to production?", "classes": ["production"], "at": PAST},
                },
                "T_WT": {
                    "id": "T_WT", "status": "need", "localWorktreePending": "m-wt",
                    "held": True, "updated": PAST,
                },
            },
            "messages": [
                {"id": "m-prop", "thread": "T_PROP", "state": "held", "text": "proposed task"},
                {"id": "m-wt", "thread": "T_WT", "state": "held", "text": "worktree task"},
            ],
            "permissions": [],
        }

        changed = stops.normalize_state(raw, now_iso=PAST)
        self.assertTrue(changed)

        # T_PROP migrated to real stop-hold, dead "held" key gone, message normalized to "queued"
        t_prop = raw["threads"]["T_PROP"]
        self.assertNotIn("held", t_prop)
        self.assertEqual(t_prop["hold"]["by"], "user")
        self.assertTrue(t_prop["hold"]["stop"])
        self.assertTrue(t_prop["hold"]["legacyProposal"])
        self.assertEqual(raw["messages"][0]["state"], "queued")

        # T_FALSE stripped cleanly without adding a hold
        t_false = raw["threads"]["T_FALSE"]
        self.assertNotIn("held", t_false)
        self.assertNotIn("hold", t_false)

        # T_ASK migrated from heldAsk -> pendingAsk
        t_ask = raw["threads"]["T_ASK"]
        self.assertNotIn("heldAsk", t_ask)
        self.assertEqual(t_ask["pendingAsk"]["q"], "Deploy to production?")

        # Worktree-pending message keeps its "held" state
        self.assertEqual(raw["messages"][1]["state"], "held")

    def test_sqlite_and_state_json_load_backwards_compat(self):
        with tempfile.TemporaryDirectory(prefix="board-legacy-load-") as td:
            db_path = pathlib.Path(td) / "board.db"
            repo = db.SqliteBoardStore(db_path)
            legacy_snapshot = {
                "threads": {
                    "T1": {"id": "T1", "title": "legacy", "status": "need", "held": True, "updated": PAST,
                           "heldAsk": {"q": "Publish package?", "classes": ["publish"], "at": PAST}},
                },
                "messages": [{"id": "m1", "thread": "T1", "state": "held", "text": "go", "at": PAST}],
                "permissions": [],
                "alwaysAllowed": {},
            }
            repo.write_state(legacy_snapshot)
            loaded = repo.read_state()
            self.assertIsNotNone(loaded)
            assert loaded is not None
            # _recover normalizes SQLite-loaded state identically to state.json
            normalized = store._recover(loaded)
            t1 = normalized["threads"]["T1"]
            self.assertNotIn("held", t1)
            self.assertNotIn("heldAsk", t1)
            self.assertTrue(t1["hold"]["legacyProposal"])
            self.assertEqual(t1["pendingAsk"]["q"], "Publish package?")
            self.assertEqual(normalized["messages"][0]["state"], "queued")

    def test_stops_folds_pendingAsk_and_block_strictly_without_24h_auto_expiry(self):
        # pendingAsk (and un-migrated legacy heldAsk) surface as needs/pending-ask/user
        t_pending = {"status": "need", "pendingAsk": {"q": "Deploy image?", "at": PAST}}
        eff = stops.effective_state(t_pending, NOW)
        self.assertEqual((eff.state, eff.blocker, eff.kind, eff.owner, eff.until),
                         ("needs", "needs", "pending-ask", "user", ""))
        blk = stops.block_of(t_pending, NOW)
        self.assertEqual(blk, {"blocker": "needs", "kind": "pending-ask", "owner": "user",
                               "until": "", "since": PAST, "why": "Deploy image?"})

        # Explicit unified `block` slot projects cleanly without fabricating expiry
        t_block = {"status": "need", "block": {"blocker": "wait", "kind": "condition", "owner": "board",
                                               "since": PAST, "why": "waiting on PR #10"}}
        eff_b = stops.effective_state(t_block, NOW)
        self.assertEqual((eff_b.state, eff_b.blocker, eff_b.kind, eff_b.owner, eff_b.until),
                         ("working", "wait", "condition", "board", ""))
        # Strictly NO 24h auto-expiry timer: unchanged after 24h and 30 days
        self.assertEqual(eff_b, stops.effective_state(t_block, NOW + 86400))
        self.assertEqual(eff_b, stops.effective_state(t_block, NOW + 30 * 86400))

        # Orchestrator hold, waitFor, handoff, parked outside also have ZERO fabricated 24h expiry
        for t in (
            {"status": "need", "hold": {"by": "orchestrator", "at": PAST, "why": "kept"}},
            {"status": "need", "hold": {"by": "user", "at": PAST, "why": "paused", "stop": True}},
            {"status": "need", "waitFor": {"text": "T1 closes", "at": PAST}},
            {"status": "need", "handoff": {"item": "check PR", "at": PAST}},
            {"status": "need", "parked": {"on": "outside", "at": PAST, "note": "vendor"}},
        ):
            e0 = stops.effective_state(t, NOW)
            self.assertEqual(e0.until, "")
            self.assertEqual(e0, stops.effective_state(t, NOW + 86400))
            self.assertEqual(e0, stops.effective_state(t, NOW + 30 * 86400))

    def test_api_stop_accepts_force_flag(self):
        self.assertTrue(hasattr(web.H, "_stop_thread"))
        store.state["threads"]["T_API"] = {
            "id": "T_API", "title": "api", "cwd": str(TMP), "driver": "board",
            "status": "working", "run": "running", "runner": True, "stopFile": str(TMP / "api-stop"),
        }
        store.state["messages"] = [{"id": "m-api", "thread": "T_API", "state": "running", "text": "go", "at": PAST}]
        proc = store.procs["T_API"] = SimpleNamespace(pid=66666)
        with mock.patch.object(runs, "kill_tree") as kill:
            threadcontrol.stop_one("T_API", "stopped by you", "user", force=True)
            kill.assert_called_once_with(proc)
        self.assertEqual(store.state["threads"]["T_API"]["run"], "idle")


if __name__ == "__main__":
    unittest.main()

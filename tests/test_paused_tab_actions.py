"""Real HTTP + SQLite tests for the dedicated Paused tab, pure Waiting tab, and contextual per-tab bulk actions."""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-paused-tab-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, db, holds, payload, runs, store, web

assert config.DATA == TMP, "tests must never touch the real data folder"


class PausedTabAndActionsHTTP(unittest.TestCase):
    def setUp(self):
        with store.lock:
            store.state.clear()
            store.state.update({
                "threads": {
                    "ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "run": "idle", "driver": "board"},
                },
                "messages": [],
                "permissions": [],
                "batches": {},
                "alwaysAllowed": {},
            })
            store.procs.clear()
            store._db = db.SqliteBoardStore(TMP / f"board-{time.time_ns()}.db")
        store.save_and_push()
        self.started: list[tuple[str, str]] = []
        self.stopped: list[str] = []
        self._orig_start = runs.start_run
        self._orig_stop = runs.stop_run
        runs.start_run = lambda tid, msg: self.started.append((tid, str(msg.get("text") or "")))
        runs.stop_run = lambda tid: self.stopped.append(tid)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        runs.start_run = self._orig_start
        runs.stop_run = self._orig_stop

    def req(self, method: str, path: str, body: dict | None = None, *, auth: bool = True, agent: str = ""):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": f"127.0.0.1:{config.PORT}"}
        if auth:
            headers["Origin"] = f"http://127.0.0.1:{config.PORT}"
            headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        if agent:
            headers["X-Board-Thread"] = agent
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        if raw is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(raw))
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        return resp.status, data

    def test_tab_separation_and_counts_across_all_categories(self):
        future = "2099-01-01T00:00:00Z"
        with store.lock:
            store.state["threads"].update({
                "T_NEED_OK": {"id": "T_NEED_OK", "title": "ready", "status": "need", "complete": True, "driver": "board", "updated": "2026-12-17T10:00:00Z"},
                "T_WORK": {"id": "T_WORK", "title": "running", "status": "working", "run": "running", "driver": "board"},
                "T_HOLD_USER": {"id": "T_HOLD_USER", "title": "user hold", "status": "need", "driver": "board",
                                "hold": {"by": "user", "why": "stopped to inspect", "stop": True}},
                "T_HOLD_ORCH": {"id": "T_HOLD_ORCH", "title": "orch hold", "status": "need", "driver": "board",
                                "hold": {"by": "orchestrator", "why": "waiting for judge"}},
                "T_LEGACY_HELD": {"id": "T_LEGACY_HELD", "title": "proposal", "status": "need", "driver": "board",
                                  "hold": {"by": "user", "why": "legacy proposal awaits start or discard", "stop": True, "legacyProposal": True}},
                "T_SCHED": {"id": "T_SCHED", "title": "scheduled", "status": "need", "driver": "board",
                            "startWhen": {"text": "after T_WORK", "conds": [{"kind": "thread_done", "thread": "T_WORK"}]}},
                "T_WAITFOR": {"id": "T_WAITFOR", "title": "dep wait", "status": "need", "driver": "board",
                              "waitFor": {"text": "PR #12 merged"}},
                "T_CLOUD_SLOT": {"id": "T_CLOUD_SLOT", "title": "cloud slot", "status": "working", "run": "idle", "driver": "board",
                                 "cloud": True, "slotWait": {"since": "2026-12-17T09:00:00Z", "msg": "m-slot",
                                                             "text": "waits for a free codex slot (2 running)"}},
                "T_SNOOZED": {"id": "T_SNOOZED", "title": "snoozed hold", "status": "need", "driver": "board",
                              "hold": {"by": "user", "why": "later"}, "snoozeUntil": future},
                "T_BLOCKED": {"id": "T_BLOCKED", "title": "blocked start", "status": "need", "driver": "board",
                              "startWhen": {"text": "after T0", "blocked": "T0 was discarded"}},
                "T_DONE": {"id": "T_DONE", "title": "finished", "status": "done", "driver": "board"},
            })
            store.state["messages"].append({"id": "m-slot", "thread": "T_CLOUD_SLOT", "state": "queued", "text": "go", "at": "2026-12-17T09:00:00Z"})
        store.save_and_push()

        st, state = self.req("GET", "/api/state")
        self.assertEqual(st, 200)
        tabs = {tid: t["tab"] for tid, t in state["threads"].items() if tid != "ORCH"}
        self.assertEqual(tabs["T_NEED_OK"], "need")
        self.assertEqual(tabs["T_BLOCKED"], "need")
        self.assertEqual(tabs["T_WORK"], "working")
        self.assertEqual(tabs["T_HOLD_USER"], "paused")
        self.assertEqual(tabs["T_HOLD_ORCH"], "paused")
        self.assertEqual(tabs["T_LEGACY_HELD"], "paused")
        self.assertEqual(tabs["T_SCHED"], "waiting")
        self.assertEqual(tabs["T_WAITFOR"], "waiting")
        self.assertEqual(tabs["T_CLOUD_SLOT"], "waiting")
        self.assertEqual(tabs["T_SNOOZED"], "waiting")
        self.assertEqual(tabs["T_DONE"], "done")

        st, paused_only = self.req("GET", "/api/threads?tab=paused")
        self.assertEqual(st, 200)
        self.assertEqual(set(paused_only["threads"]), {"T_HOLD_USER", "T_HOLD_ORCH", "T_LEGACY_HELD"})
        self.assertEqual(paused_only["tabCounts"], {"need": 2, "working": 1, "paused": 3, "waiting": 4, "done": 1, "all": 11})

        lazy = payload.page_state(store.state, lazy=True)
        self.assertEqual(lazy["tabCounts"]["paused"], 3)
        self.assertIn("T_HOLD_USER", lazy["threads"])
        self.assertFalse(lazy["threads"]["T_HOLD_USER"].get("lazyStub"))

    def test_stop_working_moves_stopped_threads_into_paused(self):
        with store.lock:
            store.state["threads"].update({
                "T_R1": {"id": "T_R1", "title": "run 1", "status": "working", "run": "running", "driver": "board"},
                "T_R2": {"id": "T_R2", "title": "run 2", "status": "working", "run": "running", "driver": "board"},
            })
            store.state["threads"]["ORCH"]["run"] = "running"
        store.save_and_push()

        # Scoped stop from Working tab stops only selected work threads and moves them to Paused.
        st, res = self.req("POST", "/api/stop-all", {"threads": ["T_R1", "T_R2"]})
        self.assertEqual(st, 200)
        self.assertEqual(set(res["stopped"]), {"T_R1", "T_R2"})
        self.assertEqual(set(self.stopped), {"T_R1", "T_R2"})

        st, state = self.req("GET", "/api/state")
        self.assertEqual(st, 200)
        self.assertEqual(state["threads"]["T_R1"]["tab"], "paused")
        self.assertEqual(state["threads"]["T_R2"]["tab"], "paused")
        self.assertEqual(state["threads"]["T_R1"]["hold"]["by"], "user")
        self.assertEqual(state["threads"]["ORCH"]["run"], "running")

    def test_single_stop_moves_work_thread_into_paused(self):
        with store.lock:
            store.state["threads"]["T_S1"] = {"id": "T_S1", "title": "single", "status": "working", "run": "running", "driver": "board"}
        store.save_and_push()
        st, res = self.req("POST", "/api/stop", {"thread": "T_S1"})
        self.assertEqual((st, res["ok"]), (200, True))
        self.assertEqual(self.stopped, ["T_S1"])
        st, state = self.req("GET", "/api/state")
        self.assertEqual(state["threads"]["T_S1"]["tab"], "paused")
        self.assertEqual(state["threads"]["T_S1"]["hold"]["by"], "user")

    def test_resume_held_lifts_only_flow_holds_in_paused(self):
        future = "2099-01-01T00:00:00Z"
        with store.lock:
            store.state["threads"].update({
                "T_U": {"id": "T_U", "title": "user hold", "status": "need", "driver": "board",
                        "hold": {"by": "user", "why": "paused", "stop": True}},
                "T_O": {"id": "T_O", "title": "orch hold", "status": "need", "driver": "board",
                        "hold": {"by": "orchestrator", "why": "judge"}},
                "T_P": {"id": "T_P", "title": "proposal", "status": "need", "driver": "board",
                        "hold": {"by": "board", "why": "flow hold"}},
                "T_Z": {"id": "T_Z", "title": "snoozed hold", "status": "need", "driver": "board",
                        "hold": {"by": "orchestrator", "why": "later"}, "snoozeUntil": future},
            })
        store.save_and_push()

        st, res = self.req("POST", "/api/resume-held", {"threads": ["T_U", "T_O", "T_P", "T_Z"]})
        self.assertEqual(st, 200)
        self.assertEqual(set(res["resumed"]), {"T_O", "T_P"})      # the owner's hold and the snoozed one stay
        with store.lock:
            self.assertEqual(holds.hold_of(store.state["threads"]["T_U"])["by"], "user")
            self.assertIsNone(holds.hold_of(store.state["threads"]["T_O"]))
            self.assertIsNone(holds.hold_of(store.state["threads"]["T_P"]))
            self.assertIsNotNone(holds.hold_of(store.state["threads"]["T_Z"]))

    def test_resume_held_keeps_customer_and_production_holds(self):
        with store.lock:
            store.state["threads"].update({
                "T_CUST": {"id": "T_CUST", "title": "fix customer invoice sync", "status": "need", "driver": "board",
                           "hold": {"by": "orchestrator", "why": "judge"}},
                "T_PROD": {"id": "T_PROD", "title": "rollout", "status": "need", "driver": "board",
                           "hold": {"by": "board", "why": "waiting on production deploy window"}},
                "T_PLAIN": {"id": "T_PLAIN", "title": "refactor parser", "status": "need", "driver": "board",
                            "hold": {"by": "orchestrator", "why": "judge"}},
            })
        store.save_and_push()
        st, state = self.req("GET", "/api/state")
        th = state["threads"]
        self.assertTrue(th["T_CUST"].get("holdHard"))
        self.assertTrue(th["T_PROD"].get("holdHard"))
        self.assertFalse(th["T_PLAIN"].get("holdHard"))
        for body in ({}, {"threads": ["T_CUST", "T_PROD", "T_PLAIN"]}):
            st, res = self.req("POST", "/api/resume-held", body)
            self.assertEqual(st, 200)
            self.assertEqual(res["resumed"], ["T_PLAIN"])
            with store.lock:
                self.assertIsNotNone(holds.hold_of(store.state["threads"]["T_CUST"]))
                self.assertIsNotNone(holds.hold_of(store.state["threads"]["T_PROD"]))
                self.assertIsNone(holds.hold_of(store.state["threads"]["T_PLAIN"]))
            with store.lock:
                store.state["threads"]["T_PLAIN"]["hold"] = {"by": "orchestrator", "why": "judge"}

    def test_working_tab_stop_names_the_selected_rows_it_left_alone(self):
        with store.lock:
            store.state["threads"].update({
                "T_RUN": {"id": "T_RUN", "title": "runs", "status": "working", "run": "running", "driver": "board"},
                "T_ASKS": {"id": "T_ASKS", "title": "asks", "status": "working", "run": "running", "driver": "board"},
                "T_ENDED": {"id": "T_ENDED", "title": "ended", "status": "need", "run": "idle", "driver": "board"},
            })
            store.state["permissions"].append({"id": "p-asks", "thread": "T_ASKS", "state": "waiting", "at": "2026-12-27T10:00:00Z"})
        store.save_and_push()
        # The page drew all three in Working; since then one waits on a permission card and one ended.
        st, res = self.req("POST", "/api/stop-all", {"threads": ["T_RUN", "T_ASKS", "T_ENDED", "T_GONE"]})
        self.assertEqual(st, 200)
        self.assertEqual(res["stopped"], ["T_RUN"])
        self.assertEqual(self.stopped, ["T_RUN"])
        self.assertEqual(set(res["skipped"]), {"T_ASKS", "T_ENDED", "T_GONE"})
        self.assertIn("needs you", res["skipped"]["T_ASKS"])
        self.assertIn("no longer running", res["skipped"]["T_ENDED"])
        self.assertIn("no such thread", res["skipped"]["T_GONE"])
        with store.lock:
            self.assertEqual(holds.hold_of(store.state["threads"]["T_RUN"])["by"], "user")
            self.assertIsNone(holds.hold_of(store.state["threads"]["T_ASKS"]))
            self.assertEqual(store.state["threads"]["T_ASKS"]["run"], "running")

    def test_resume_selection_that_names_the_orchestrator_keeps_its_hold(self):
        with store.lock:
            store.state["threads"]["ORCH"]["hold"] = {"by": "user", "why": "stopped to look", "stop": True}
        store.save_and_push()
        st, res = self.req("POST", "/api/resume-held", {"tab": "paused", "threads": ["ORCH"]})
        self.assertEqual(st, 200)
        self.assertEqual((res["resumed"], list(res["skipped"])), ([], ["ORCH"]))
        self.assertIn("Resume all held", res["skipped"]["ORCH"])
        with store.lock:
            self.assertEqual(holds.hold_of(store.state["threads"]["ORCH"])["by"], "user")

    def test_paused_tab_resume_names_a_held_row_that_waits_on_a_permission(self):
        with store.lock:
            store.state["threads"]["T_CARD"] = {"id": "T_CARD", "title": "asks", "status": "need", "driver": "board",
                                               "hold": {"by": "orchestrator", "why": "judge"}}
            store.state["permissions"].append({"id": "p-card", "thread": "T_CARD", "state": "waiting", "at": "2026-12-27T10:00:00Z"})
        store.save_and_push()
        st, state = self.req("GET", "/api/state")
        self.assertEqual(state["threads"]["T_CARD"]["tab"], "need")
        st, res = self.req("POST", "/api/resume-held", {"tab": "paused", "threads": ["T_CARD"]})
        self.assertEqual(st, 200)
        self.assertEqual((res["resumed"], list(res["skipped"])), ([], ["T_CARD"]))
        self.assertIn("needs you", res["skipped"]["T_CARD"])
        with store.lock:
            self.assertIsNotNone(holds.hold_of(store.state["threads"]["T_CARD"]))

    def test_start_waiting_starts_startwhen_and_wakes_snoozed_without_forcing_slot_or_waitfor(self):
        future = "2099-01-01T00:00:00Z"
        with store.lock:
            store.state["threads"].update({
                "T_SW": {"id": "T_SW", "title": "scheduled", "status": "need", "driver": "board",
                         "startWhen": {"text": "tomorrow 09:00", "conds": [{"kind": "after", "at": future}]}},
                "T_SN": {"id": "T_SN", "title": "snoozed", "status": "need", "driver": "board",
                         "needs": "pick option", "snoozeUntil": future},
                "T_SLOT": {"id": "T_SLOT", "title": "cloud slot", "status": "working", "run": "idle", "driver": "board",
                           "cloud": True, "slotWait": {"since": "2026-12-17T09:00:00Z", "msg": "m-sl",
                                                       "text": "waits for a free codex slot (2 running)"}},
                "T_DEP": {"id": "T_DEP", "title": "wait for pr", "status": "need", "driver": "board",
                          "waitFor": {"text": "PR #42 merged"}},
                "T_PAUSED": {"id": "T_PAUSED", "title": "held", "status": "need", "driver": "board",
                             "hold": {"by": "user", "why": "stopped"}},
            })
            store.state["messages"].extend([
                {"id": "m-sw", "thread": "T_SW", "state": "pending", "text": "Run scheduled task", "at": "2026-12-17T09:00:00Z"},
                {"id": "m-sl", "thread": "T_SLOT", "state": "queued", "text": "Cloud slot task", "at": "2026-12-17T09:00:00Z"},
            ])
        store.save_and_push()

        # Agents/unauthenticated callers must be refused.
        st_unauth, _ = self.req("POST", "/api/start-waiting", {}, auth=False, agent="ORCH")
        self.assertEqual(st_unauth, 403)
        self.assertTrue(web.needs_user("/api/start-waiting", {}))

        st, res = self.req("POST", "/api/start-waiting", {})
        self.assertEqual(st, 200)
        self.assertEqual(res["started"], ["T_SW"])
        self.assertEqual(res["woken"], ["T_SN"])
        self.assertEqual(set(res["skipped"]), {"T_SLOT", "T_DEP"})
        self.assertTrue(any(tid == "T_SW" for tid, _ in self.started))
        self.assertFalse(any(tid in ("T_SLOT", "T_DEP", "T_PAUSED") for tid, _ in self.started))

        st, state = self.req("GET", "/api/state")
        self.assertEqual(st, 200)
        self.assertNotIn("startWhen", state["threads"]["T_SW"])
        self.assertEqual(state["threads"]["T_SW"]["tab"], "working")
        self.assertNotIn("snoozeUntil", state["threads"]["T_SN"])
        self.assertEqual(state["threads"]["T_SN"]["tab"], "need")
        self.assertEqual(state["threads"]["T_SLOT"]["tab"], "waiting")
        self.assertEqual(state["threads"]["T_DEP"]["tab"], "waiting")
        self.assertEqual(state["threads"]["T_PAUSED"]["tab"], "paused")


if __name__ == "__main__":
    unittest.main()

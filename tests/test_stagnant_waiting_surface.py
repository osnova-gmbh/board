"""Zero-mock tests for T915: surfacing stagnant parked/exhausted, outside outage,
10-continue brake, and non-done hold threads into Needs You, plus snooze expiry resurfacing.
"""
import http.cookiejar
import http.server
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-t915-"))
os.environ["BOARD_DATA"] = str(TMP)
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import test_index_ui as ui
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import brakes, config, holds, limits, payload, rounds, status, store, web
assert config.DATA == TMP


def stamp(offset_s: float = 0) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + offset_s))


class RuntimeClassificationAndSnooze(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": [], "orchRounds": {"on": True, "seen": {}}})
        store.procs.clear()
        if store.DECISIONS_LOG.exists():
            store.DECISIONS_LOG.unlink()

    def _tab_both(self, tid: str) -> tuple[str, str]:
        view = payload.page_state(store.state)
        t = view["threads"][tid]
        api_tab = t["tab"]
        if not ui.NODE:
            return api_tab, api_tab
        script = (f"S.messages={json.dumps(view['messages'])}; S.permissions={json.dumps(view['permissions'])};"
                  f"console.log(JSON.stringify(tabOf({json.dumps(t)})));")
        return api_tab, ui.run(script)

    def test_runtime_four_stagnant_categories_surface_in_needs_you_while_running_and_waitfor_stay_put(self):
        now = stamp()
        base = {"status": "need", "driver": "board", "run": "idle", "updated": now, "needs": "", "options": []}
        store.state["threads"].update({
            "ORCH": {**base, "id": "ORCH", "title": "orchestrator", "waitingProbe": "fixture-hold"},
            "T_OUTSIDE": {**base, "id": "T_OUTSIDE", "title": "Azure outage"},
            "T_QUOTA": {**base, "id": "T_QUOTA", "title": "Quota outage"},
            "T_BRAKE10": {**base, "id": "T_BRAKE10", "title": "10-continue brake"},
            "T_BRAKE10_END": {**base, "id": "T_BRAKE10_END", "title": "10-continue brake past its end"},
            "T_RATE": {**base, "id": "T_RATE", "title": "Hourly rate brake"},
            "T_HOLD_U": {**base, "id": "T_HOLD_U", "title": "User hold"},
            "T_HOLD_O": {**base, "id": "T_HOLD_O", "title": "Orchestrator hold"},
            "T_HOLD_DONE": {**base, "id": "T_HOLD_DONE", "title": "Done hold", "status": "done",
                            "hold": {"by": "user", "why": "archived", "at": now}},
            "T_WAITFOR": {**base, "id": "T_WAITFOR", "title": "Waiting on upstream PR",
                          "waitFor": {"text": "PR osnova-gmbh/board#999 merged", "conds": [{"pr": "osnova-gmbh/board#999"}]},
                          "parked": {"on": "outside", "note": "PR osnova-gmbh/board#999 merged", "at": now}},
            "T_RUNNING": {**base, "id": "T_RUNNING", "title": "Actively working", "status": "working", "run": "running"},
            "T_HANDOFF": {**base, "id": "T_HANDOFF", "title": "Missing proof handoff",
                          "handoff": {"item": "missing live verification proof", "why": "incomplete report", "at": now},
                          "parked": {"on": "orchestrator", "note": "missing live verification proof", "at": now}},
        })
        for tid in ("T_OUTSIDE", "T_QUOTA", "T_BRAKE10", "T_BRAKE10_END", "T_RATE"):
            store.state["messages"].append({"id": f"m-{tid}", "thread": tid, "state": "answered", "at": now,
                                            "answeredAt": now, "answer": "Report.", "summary": "Summarized."})

        with store.lock:
            m_out = next(m for m in store.state["messages"] if m["thread"] == "T_OUTSIDE")
            status.park("T_OUTSIDE", store.state["threads"]["T_OUTSIDE"], m_out,
                        "Azure OpenAI 503 outage", ground={"on": "outside", "why": "provider outage"})

            m_quota = next(m for m in store.state["messages"] if m["thread"] == "T_QUOTA")
            m_quota["state"] = "failed"
            limits.hold("T_QUOTA", store.state["threads"]["T_QUOTA"], m_quota, "run", "4:30am")

            m_b10 = next(m for m in store.state["messages"] if m["thread"] == "T_BRAKE10")
            limits.rest("T_BRAKE10", store.state["threads"]["T_BRAKE10"], m_b10, time.time() + 1200, "brake",
                        "brake: 10 automatic continues in a row (limit 10)", event=False)
            m_end = next(m for m in store.state["messages"] if m["thread"] == "T_BRAKE10_END")
            limits.rest("T_BRAKE10_END", store.state["threads"]["T_BRAKE10_END"], m_end, time.time() - 60, "brake",
                        "brake: 10 automatic continues in a row (limit 10)", event=False)

            m_rate = next(m for m in store.state["messages"] if m["thread"] == "T_RATE")
            limits.rest("T_RATE", store.state["threads"]["T_RATE"], m_rate, time.time() + 1200, "brake",
                        "brake: 40 engine decisions in the last hour (limit 40)", event=False)

            holds.put("T_HOLD_U", store.state["threads"]["T_HOLD_U"], "paused by operator", "user", stop=True)
            holds.put("T_HOLD_O", store.state["threads"]["T_HOLD_O"], "moved to cloud", "orchestrator", stop=False)

        self.assertTrue(brakes.is_continue_brake("brake: 10 automatic continues in a row (limit 10)"))
        self.assertFalse(brakes.is_continue_brake("brake: 40 engine decisions in the last hour (limit 40)"))

        expected = {
            "T_OUTSIDE": "need",
            "T_QUOTA": "need",
            "T_BRAKE10": "waiting",          # its rest still runs: the board goes on by itself, nothing is asked
            "T_BRAKE10_END": "need",         # past its end and still stopped: stagnant, so it shows
            "T_HOLD_U": "paused",
            "T_HOLD_O": "paused",
            "T_HOLD_DONE": "done",
            "T_RATE": "waiting",
            "T_WAITFOR": "waiting",
            "T_RUNNING": "working",
            "T_HANDOFF": "waiting",
        }
        for tid, want in expected.items():
            with self.subTest(tid=tid):
                api_tab, js_tab = self._tab_both(tid)
                self.assertEqual((api_tab, js_tab), (want, want))

        # Recovery action buttons are present on surfaced threads.
        for tid in ("T_OUTSIDE", "T_QUOTA", "T_BRAKE10", "T_BRAKE10_END"):
            labels = [o["label"] for o in store.state["threads"][tid]["options"]]
            self.assertIn("continue", labels, tid)
            self.assertIn("retry", labels, tid)
            self.assertFalse(any(o.get("rec") for o in store.state["threads"][tid]["options"]), tid)
        self.assertEqual([o["label"] for o in store.state["threads"]["T_HOLD_U"]["options"]], [holds.RELEASE_LABEL])

        # Exhaust 3 ORCH review rounds on T_HANDOFF -> surfaces in Needs You with concise summary & continue/retry buttons.
        for attempt in range(3):
            sent = rounds.run_round(time.time() + attempt * 1200, force=True)
            self.assertIn("missing live verification proof", sent or "")
            queued = [m for m in store.state["messages"] if m["thread"] == "ORCH" and m["state"] == "queued"]
            self.assertEqual(len(queued), 1)
            with store.lock:
                queued[0].update(state="answered", answer="Checked.", answeredAt=stamp(), summary={})
        rounds.run_round(time.time() + 4000, force=True)
        h = store.state["threads"]["T_HANDOFF"]
        self.assertEqual(h["status"], "need")
        self.assertNotIn("handoff", h)
        self.assertNotIn("parked", h)
        self.assertIn("missing live verification proof", h["needs"])
        self.assertIn("three review rounds", h["needs"])
        self.assertEqual([o["label"] for o in h["options"][:2]], ["continue", "retry"])
        self.assertEqual(self._tab_both("T_HANDOFF"), ("need", "need"))

    def test_http_snooze_and_auto_resurface_on_expiry(self):
        now = stamp()
        base = {"status": "need", "driver": "board", "run": "idle", "updated": now, "needs": "", "options": []}
        store.state["threads"].update({
            "ORCH": {**base, "id": "ORCH", "title": "orchestrator"},
            "T_OUT": {**base, "id": "T_OUT", "parked": {"on": "outside", "note": "Azure quota error", "at": now}},
            "T_BRK": {**base, "id": "T_BRK",
                      "limit": {"until": stamp(-60), "rest": "brake", "why": "brake: 10 automatic continues in a row (limit 10)"},
                      "parked": {"on": "board", "note": "a brake of the decision engine", "at": now}},
            "T_HLD": {**base, "id": "T_HLD", "hold": {"by": "user", "why": "wait for operator", "at": now}},
            "T_PRK": {**base, "id": "T_PRK", "needs": "The orchestrator left this handoff unresolved after three review rounds: missing proof",
                      "options": status.recovery_options("missing proof", rec=True)},
        })
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        old_port, old_hosts, old_origins = config.PORT, web.HOSTS, web.ORIGINS
        config.PORT = server.server_port
        web.HOSTS = {f"127.0.0.1:{server.server_port}"}
        web.ORIGINS = {f"http://127.0.0.1:{server.server_port}"}
        worker.start()
        url = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

        def get_state():
            with opener.open(url + "/api/state", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                return json.load(resp)

        def post_json(path: str, body: dict):
            req = urllib.request.Request(  # noqa: S310 -- localhost test server only
                url + path, data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": url}, method="POST",
            )
            with opener.open(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                return json.load(resp)

        try:
            with opener.open(url + "/login", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            tids = ("T_OUT", "T_BRK", "T_HLD", "T_PRK")
            expected_tabs = {"T_OUT": "need", "T_BRK": "need", "T_HLD": "paused", "T_PRK": "need"}
            initial = get_state()["threads"]
            self.assertEqual({tid: initial[tid]["tab"] for tid in tids}, expected_tabs)

            # Snooze all four via HTTP -> move to waiting.
            for tid in tids:
                res = post_json("/api/snooze", {"thread": tid, "hours": 1})
                self.assertTrue(res["ok"] and res["until"])
            snoozed = get_state()["threads"]
            self.assertEqual({tid: snoozed[tid]["tab"] for tid in tids}, dict.fromkeys(tids, "waiting"))

            # Expire snoozes in the future -> watcher clears snoozeUntil, persists, and returns threads to need/paused.
            future_now = time.time() + 7200
            resurfaced = status.resurface_expired_snoozes(now_s=future_now)
            self.assertEqual(set(resurfaced), set(tids))
            store.flush()
            saved = store.load()["threads"]
            after = get_state()["threads"]
            for tid in tids:
                self.assertNotIn("snoozeUntil", saved[tid])
                self.assertNotIn("snoozeUntil", after[tid])
                self.assertEqual(after[tid]["tab"], expected_tabs[tid])
        finally:
            server.shutdown()
            worker.join(timeout=5)
            server.server_close()
            config.PORT, web.HOSTS, web.ORIGINS = old_port, old_hosts, old_origins
            store.flush()


class StartupClassificationRealServer(unittest.TestCase):
    def test_real_server_startup_surfaces_stagnant_threads_and_preserves_waitfor_and_active_snooze(self):
        data = pathlib.Path(tempfile.mkdtemp(prefix="board-t915-srv-"))
        now = stamp()
        past = stamp(-300)
        future = stamp(7200)
        state = {
            "threads": {
                "ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done", "driver": "board", "run": "idle",
                         "hold": {"by": "user", "why": "isolated startup test", "at": now}},
                "T_OUTSIDE": {"id": "T_OUTSIDE", "title": "Azure outage", "status": "working", "driver": "board", "run": "idle",
                              "updated": now, "needs": "", "options": [],
                              "parked": {"on": "outside", "note": "Azure quota exceeded", "why": "provider outage", "at": now}},
                "T_BRAKE10": {"id": "T_BRAKE10", "title": "Continue brake", "status": "working", "driver": "board", "run": "idle",
                              "updated": now, "needs": "", "options": [],
                              "limit": {"until": future, "rest": "brake", "why": "brake: 10 automatic continues in a row (limit 10)"},
                              "parked": {"on": "board", "note": "a brake of the decision engine", "at": now}},
                "T_HOLD": {"id": "T_HOLD", "title": "Held thread", "status": "working", "driver": "board", "run": "idle",
                           "updated": now, "needs": "", "options": [],
                           "hold": {"by": "orchestrator", "why": "kept for operator check", "at": now}},
                "T_EXHAUSTED": {"id": "T_EXHAUSTED", "title": "3-retry exhausted", "status": "need", "driver": "board", "run": "idle",
                                "updated": now, "needs": "", "options": [],
                                "handoff": {"item": "incomplete report: missing live proof", "at": now},
                                "parked": {"on": "orchestrator", "note": "incomplete report: missing live proof", "at": now}},
                "T_WAITFOR": {"id": "T_WAITFOR", "title": "Waiting on upstream", "status": "need", "driver": "board", "run": "idle",
                              "updated": now, "needs": "", "options": [],
                              "waitFor": {"text": "it is 01 Jan 2099, 00:00", "conds": [{"at": "2099-01-01T00:00:00Z"}], "set": now},
                              "parked": {"on": "outside", "note": "waiting on upstream", "at": now}},
                "T_SNOOZED": {"id": "T_SNOOZED", "title": "Actively snoozed outage", "status": "need", "driver": "board", "run": "idle",
                              "updated": now, "needs": "", "options": [], "snoozeUntil": future,
                              "parked": {"on": "outside", "note": "Azure outage", "at": now}},
                "T_EXPIRED_SNOOZE": {"id": "T_EXPIRED_SNOOZE", "title": "Expired snooze hold", "status": "need", "driver": "board", "run": "idle",
                                     "updated": now, "needs": "", "options": [], "snoozeUntil": past,
                                     "hold": {"by": "user", "why": "snooze ended", "at": now}},
            },
            "messages": [
                {"id": "orch-r3", "thread": "ORCH", "state": "answered", "at": now, "answeredAt": now, "answer": "Still not acted."},
            ],
            "permissions": [],
            "orchRounds": {
                "on": False,
                "seen": {
                    "T_EXHAUSTED": {
                        "msg": "orch-r3",
                        "misses": 2,
                        "handoff": {"item": "incomplete report: missing live proof", "at": now},
                    }
                },
            },
        }
        (data / "state.json").write_text(json.dumps(state), encoding="utf-8")
        # settle_routine off: this checks where startup puts each thread; board/settle.py, which settles the
        # routine ones afterwards, has its own test (tests/test_routine_needs_you.py)
        (data / "settings.json").write_text(json.dumps({"ci_watch": False, "settle_routine": False}), encoding="utf-8")
        (data / "policy.json").write_text(json.dumps({"preset": "strict"}), encoding="utf-8")

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        env.update(
            BOARD_PORT=str(port),
            BOARD_DATA=str(data),
            BOARD_SETTINGS=str(data / "settings.json"),
            BOARD_AUTHORITY=str(data / "authority.md"),
            BOARD_POLICY=str(data / "policy.json"),
            BOARD_SELF_UPDATE="0",
            BOARD_CLEANUP="0",
            BOARD_NO_BROWSER="1",
        )
        log = data / "stderr.log"
        with log.open("wb") as err, subprocess.Popen([sys.executable, "-I", "server.py"], cwd=ROOT, env=env, stderr=err) as proc:
            try:
                deadline = time.monotonic() + 15
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                            break
                    except OSError:
                        time.sleep(0.05)
                else:
                    raise AssertionError(log.read_text(errors="replace"))
                url = f"http://127.0.0.1:{port}"
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                with opener.open(url + "/login", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                with opener.open(url + "/api/state", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    threads = json.load(resp)["threads"]
                self.assertEqual(threads["T_OUTSIDE"]["tab"], "need")
                self.assertEqual(threads["T_OUTSIDE"]["status"], "need")
                self.assertIn("continue", [o["label"] for o in threads["T_OUTSIDE"]["options"]])
                self.assertIn("retry", [o["label"] for o in threads["T_OUTSIDE"]["options"]])

                self.assertEqual(threads["T_BRAKE10"]["tab"], "need")
                self.assertEqual(threads["T_BRAKE10"]["status"], "need")
                self.assertIn("continue", [o["label"] for o in threads["T_BRAKE10"]["options"]])
                self.assertIn("retry", [o["label"] for o in threads["T_BRAKE10"]["options"]])

                self.assertEqual(threads["T_HOLD"]["tab"], "paused")
                self.assertEqual(threads["T_HOLD"]["status"], "need")
                self.assertEqual([o["label"] for o in threads["T_HOLD"]["options"]], [holds.RELEASE_LABEL])

                self.assertEqual(threads["T_EXHAUSTED"]["tab"], "need")
                self.assertEqual(threads["T_EXHAUSTED"]["status"], "need")
                self.assertNotIn("handoff", threads["T_EXHAUSTED"])
                self.assertNotIn("parked", threads["T_EXHAUSTED"])
                self.assertIn("incomplete report: missing live proof", threads["T_EXHAUSTED"]["needs"])
                self.assertEqual([o["label"] for o in threads["T_EXHAUSTED"]["options"][:2]], ["continue", "retry"])

                self.assertEqual(threads["T_EXPIRED_SNOOZE"]["tab"], "paused")
                self.assertNotIn("snoozeUntil", threads["T_EXPIRED_SNOOZE"])

                self.assertEqual(threads["T_WAITFOR"]["tab"], "waiting")
                self.assertEqual(threads["T_SNOOZED"]["tab"], "waiting")
            finally:
                proc.terminate()
                proc.wait(timeout=5)
        self.assertNotIn("Traceback", log.read_text(errors="replace"))


if __name__ == "__main__":
    unittest.main()

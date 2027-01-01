"""Recurring processes (board/processes.py): one persistent thread per process, its schedule (daily / cron), the
watch that runs each due slot once, the built-in morning report, deep app links on its button, and the HTTP API
(GET/POST /api/processes, POST /api/processes/<id>/run and /ack, PATCH /api/processes/<id>) on a live server."""
from __future__ import annotations

import datetime
import http.client
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from typing import Any

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-processes-"))
os.environ.setdefault("BOARD_DATA", str(TMP / "data"))
os.environ.setdefault("BOARD_SETTINGS", str(TMP / "board-settings.json"))
os.environ.setdefault("BOARD_DOTENV", "0")
(TMP / "data").mkdir(parents=True, exist_ok=True)
HERE = pathlib.Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from board import config, processes, settle, store, web


def utc(*a: int) -> float:
    return datetime.datetime(*a, tzinfo=datetime.UTC).timestamp()


class Isolated(unittest.TestCase):
    """Each test gets its own processes.json and removes the threads and messages it made."""

    def setUp(self) -> None:
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="board-proc-", dir=TMP))
        self._old_data = config.DATA
        config.DATA = self.dir
        with store.lock:
            store.state.setdefault("threads", {})
            store.state.setdefault("messages", [])
            store.state.setdefault("permissions", [])
            self._tids = set(store.state["threads"])
            self._mids = {m.get("id") for m in store.state["messages"]}

    def tearDown(self) -> None:
        with store.lock:
            for tid in set(store.state["threads"]) - self._tids:
                del store.state["threads"][tid]
            store.state["messages"][:] = [m for m in store.state["messages"] if m.get("id") in self._mids]
        config.DATA = self._old_data
        shutil.rmtree(self.dir, ignore_errors=True)

    def process_threads(self) -> list[str]:
        with store.lock:
            return [tid for tid, t in store.state["threads"].items() if t.get("kind") == "process"]


class Schedules(unittest.TestCase):
    def test_daily_slot_is_the_next_time_of_day_in_utc(self) -> None:
        sch = processes.check_schedule({"daily": "08:00"})
        self.assertEqual(sch, {"daily": "08:00", "tz": "utc"})
        self.assertEqual(processes.next_run(sch, utc(2027, 1, 1, 7, 59)), utc(2027, 1, 1, 8, 0))
        self.assertEqual(processes.next_run(sch, utc(2027, 1, 1, 8, 0)), utc(2027, 1, 2, 8, 0))
        self.assertEqual(processes.next_run(sch, utc(2027, 12, 31, 9, 0)), utc(2028, 1, 1, 8, 0))

    def test_cron_weekdays_steps_and_lists(self) -> None:
        weekdays = processes.check_schedule({"cron": "30  6 * * 1-5"})
        self.assertEqual(weekdays["cron"], "30 6 * * 1-5")
        # 2027-01-01 is a Friday: the next weekday 06:30 after Friday 07:00 is Monday the 4th
        self.assertEqual(processes.next_run(weekdays, utc(2027, 1, 1, 7, 0)), utc(2027, 1, 4, 6, 30))
        every15 = processes.check_schedule({"cron": "*/15 * * * *"})
        self.assertEqual(processes.next_run(every15, utc(2027, 1, 1, 7, 1)), utc(2027, 1, 1, 7, 15))
        sunday = processes.check_schedule({"cron": "0 8,20 * * 7"})
        self.assertEqual(processes.next_run(sunday, utc(2027, 1, 1, 0, 0)), utc(2027, 1, 3, 8, 0))
        self.assertEqual(processes.next_run(sunday, utc(2027, 1, 3, 8, 0)), utc(2027, 1, 3, 20, 0))

    def test_bad_schedules_are_refused_with_a_reason(self) -> None:
        for bad in ({"daily": "8am"}, {"daily": "24:00"}, {"cron": "0 8 * *"}, {"cron": "61 * * * *"},
                    {"daily": "08:00", "cron": "0 8 * * *"}, {}, {"daily": "08:00", "tz": "mars"}, "daily", {"cron": "0 0 31 2 *"}):
            with self.subTest(bad=bad), self.assertRaises(processes.ProcessError):
                sch = processes.check_schedule(bad)
                processes.next_run(sch, utc(2027, 1, 1))


class DeepLinks(unittest.TestCase):
    def test_only_app_links_pass(self) -> None:
        for good in ("#app/stats/morning-report", "#app/stats"):
            self.assertEqual(processes.check_deep_link(good), good)
        for bad in ("javascript:alert(1)", "#app/../x", "https://example.invalid/#app/stats", "#app/Stats/x",
                    "#T12", "#app/stats/morning report", 7):
            with self.subTest(bad=bad), self.assertRaises(processes.ProcessError):
                processes.check_deep_link(bad)


class PersistentThread(Isolated):
    def test_every_run_lands_on_the_same_thread_and_the_ack_settles_it(self) -> None:
        first = processes.run(processes.MORNING, "manual", now_s=utc(2027, 1, 1, 8, 0))
        tid = first["thread"]
        self.assertEqual(self.process_threads(), [tid])
        with store.lock:
            t = dict(store.state["threads"][tid])
        self.assertEqual((t["status"], t["kind"], t["driver"], t["processId"]), ("need", "process", "process", "morning-report"))
        self.assertEqual(t["options"], [{"label": "view report", "text": "view report", "rec": True,
                                         "process": "morning-report", "deep_link": "#app/stats/morning-report"}])
        self.assertIn("decision point", t["needs"])
        # the decider leaves it alone: it settles by its own ack, not by the routine settle sweep
        with store.lock:
            self.assertEqual(settle.classify(tid, store.state["threads"][tid], store.state["messages"], []), "")

        acked = processes.ack(processes.MORNING)
        self.assertEqual((acked["thread"], acked["run"]), (tid, 1))
        with store.lock:
            self.assertEqual((store.state["threads"][tid]["status"], store.state["threads"][tid]["options"]), ("done", []))

        second = processes.run(processes.MORNING, "schedule", now_s=utc(2027, 1, 2, 8, 0))
        self.assertEqual(second["thread"], tid, "the train route keeps its one thread id")
        self.assertEqual(self.process_threads(), [tid], "no second, orphan thread")
        with store.lock:
            self.assertEqual(store.state["threads"][tid]["status"], "need")
            runs = [m for m in store.state["messages"] if m.get("thread") == tid]
        self.assertEqual([m["processRun"] for m in runs], [1, 2])
        self.assertTrue(all(m["state"] == "answered" and isinstance(m["summary"], str) for m in runs))
        self.assertEqual(runs[1]["text"], "morning report · run 2 (schedule)")
        view = processes.get(processes.MORNING)
        self.assertEqual((view["runCount"], view["thread"], view["lastRun"]["acked"]), (2, tid, False))
        self.assertTrue(view["runs"][0]["acked"])

    def test_a_removed_thread_is_made_again_and_remembered(self) -> None:
        tid = processes.run(processes.MORNING, now_s=utc(2027, 1, 1, 8))["thread"]
        with store.lock:
            del store.state["threads"][tid]
        again = processes.run(processes.MORNING, now_s=utc(2027, 1, 1, 9))["thread"]
        self.assertNotEqual(again, tid)
        self.assertEqual(processes.get(processes.MORNING)["thread"], again)
        self.assertEqual(self.process_threads(), [again])

    def test_the_run_refreshes_the_multi_layer_morning_report(self) -> None:
        from board import morning_report
        now = utc(2027, 1, 1, 8)
        stamp = processes._stamp(now - 3600)
        with store.lock:
            store.state["threads"]["T9001"] = {"id": "T9001", "title": "fix the login", "status": "need",
                                               "pr": {"repo": "acme/app", "number": 7, "state": "open"},
                                               "created": stamp, "updated": stamp}
        rec = processes.run(processes.MORNING, "manual", now_s=now)
        kept = morning_report.load_data()["latest"]
        self.assertEqual(kept["generatedAt"], processes._stamp(now), "the report itself was made fresh")
        snap = processes.snapshot(processes.MORNING)
        self.assertEqual((snap["run"], snap["thread"], snap["generatedAt"]), (1, rec["thread"], kept["generatedAt"]))
        self.assertEqual(snap["counts"]["decision_points"], kept["counts"]["decision_points"])
        self.assertEqual(rec["summary"], snap["summary"])
        self.assertTrue(snap["summary"].startswith(f"{kept['counts']['decision_points']} decision point"))
        self.assertNotIn("last_report_date", morning_report.load_data(), "a manual run leaves the daily report alone")

    def test_a_scheduled_run_reuses_the_plugins_fresh_report_and_marks_the_day(self) -> None:
        from board import morning_report
        made = morning_report.generate(now=utc(2027, 1, 1, 8, 0), scheduled=True)
        processes.run(processes.MORNING, "schedule", now_s=utc(2027, 1, 1, 8, 2))
        data = morning_report.load_data()
        self.assertEqual(data["latest"]["generatedAt"], made["generatedAt"], "made minutes ago: not made twice")
        self.assertEqual(data["last_report_date"], made["date"])
        self.assertEqual(morning_report.maybe_generate_scheduled(utc(2027, 1, 1, 9))["generated"], False)


class Route(Isolated):
    """A process is a route: a permanent id, ordered stations, and per-run dispatch, delivery and KPI feedback."""

    def test_route_id_and_stations_are_first_class_and_permanent(self) -> None:
        view = processes.get(processes.MORNING)
        self.assertEqual(view["routeId"], "R-morning-report")
        self.assertEqual([st["id"] for st in view["stations"]], ["refresh", "summarize", "dispatch", "deliver"])
        processes.update(processes.MORNING, {"title": "daily digest", "schedule": {"cron": "0 6 * * 1-5"}})
        self.assertEqual(processes.get(processes.MORNING)["routeId"], "R-morning-report", "the id outlives a rename")
        self.assertEqual(processes.create({"id": "night-check"})["routeId"], "R-night-check")

    def test_a_run_records_every_station_in_order_and_the_open_closes_delivery(self) -> None:
        rec = processes.run(processes.MORNING, "manual", now_s=utc(2027, 1, 1, 8))
        self.assertEqual(rec["status"], "ok")
        self.assertEqual([(st["id"], st["status"]) for st in rec["stations"]],
                         [("refresh", "ok"), ("summarize", "ok"), ("dispatch", "ok"), ("deliver", "waiting")])
        self.assertEqual(rec["stations"][0]["note"], "made a fresh report")
        self.assertEqual(rec["stations"][2]["note"], rec["thread"])
        self.assertTrue(all(isinstance(st["ms"], int) for st in rec["stations"][:3]))
        with store.lock:
            self.assertEqual(store.state["threads"][rec["thread"]]["routeId"], "R-morning-report")
        k = processes.get(processes.MORNING)["kpis"]
        self.assertEqual((k["runs"], k["ok"], k["failed"], k["successRate"], k["ackRate"]), (1, 1, 0, 1.0, 0.0))
        processes.ack(processes.MORNING)
        last = processes.history(processes.MORNING)["runs"][-1]
        self.assertEqual(last["stations"][-1]["status"], "ok")
        k = processes.get(processes.MORNING)["kpis"]
        self.assertEqual(k["ackRate"], 1.0)
        self.assertIsInstance(k["meanAckS"], int)
        self.assertEqual(set(k["stationMeanMs"]), {"refresh", "summarize", "dispatch"})

    def test_a_failed_station_stops_the_run_and_a_scheduled_failure_adapts_with_retries(self) -> None:
        def broken(ctx: dict[str, Any]) -> str:
            raise ConnectionError("the ledger did not answer")
        kept = processes.HANDLERS[processes.MORNING]
        processes.HANDLERS[processes.MORNING] = [("refresh", kept[0][1], broken), kept[1]]
        self.addCleanup(processes.HANDLERS.__setitem__, processes.MORNING, kept)
        processes.update(processes.MORNING, {"schedule": {"daily": "08:00", "tz": "utc"}})
        with processes._lock:
            data = processes._read()
            data["processes"][processes.MORNING]["nextRunAt"] = "2027-01-01T08:00:00Z"
            processes._write(data)
        self.assertEqual(processes.tick(utc(2027, 1, 1, 8, 0), background=False), [processes.MORNING])
        view = processes.get(processes.MORNING)
        last = view["lastRun"]
        self.assertEqual(last["status"], "failed")
        self.assertEqual([(st["id"], st["status"]) for st in last["stations"]],
                         [("refresh", "failed"), ("summarize", "skipped"), ("dispatch", "ok"), ("deliver", "waiting")])
        self.assertIn("ConnectionError: the ledger did not answer", last["stations"][0]["note"])
        with store.lock:
            t = dict(store.state["threads"][last["thread"]])
        self.assertEqual(t["status"], "need")
        self.assertTrue(t["needs"].startswith("run stopped at refresh"))
        self.assertEqual(t["options"][0]["deep_link"], "#app/stats/processes")
        # adaptation: tried again after 15 min, then 30, then 60; then back to the schedule
        self.assertEqual(view["nextRunAt"], "2027-01-01T08:15:00Z")
        self.assertEqual(view["adaptations"][-1]["kind"], "retry-scheduled")
        self.assertEqual(processes.tick(utc(2027, 1, 1, 8, 15), background=False), [processes.MORNING])
        self.assertEqual(processes.get(processes.MORNING)["lastRun"]["trigger"], "retry")
        self.assertEqual(processes.get(processes.MORNING)["nextRunAt"], "2027-01-01T08:45:00Z")
        processes.HANDLERS[processes.MORNING] = kept                 # the ledger is back: the retry succeeds
        self.assertEqual(processes.tick(utc(2027, 1, 1, 8, 46), background=False), [processes.MORNING])
        view = processes.get(processes.MORNING)
        self.assertEqual((view["lastRun"]["status"], view["lastRun"]["trigger"], view["retries"]), ("ok", "retry", 0))
        self.assertEqual(view["nextRunAt"], "2027-01-02T08:00:00Z")
        self.assertEqual(view["kpis"]["successRate"], round(1 / 3, 3))
        self.assertEqual(view["lastRun"]["thread"], last["thread"], "failures and the recovery share the route's thread")

    def test_retries_are_bounded(self) -> None:
        def broken(ctx: dict[str, Any]) -> str:
            raise RuntimeError("down")
        kept = processes.HANDLERS[processes.MORNING]
        processes.HANDLERS[processes.MORNING] = [("refresh", "x", broken)]
        self.addCleanup(processes.HANDLERS.__setitem__, processes.MORNING, kept)
        now = utc(2027, 1, 1, 8)
        for _ in range(processes.MAX_RETRIES + 1):
            processes.run(processes.MORNING, "retry" if processes.get(processes.MORNING).get("retries") else "schedule",
                          now_s=now)
            now += 7200
        view = processes.get(processes.MORNING)
        self.assertEqual([a["kind"] for a in view["adaptations"]],
                         ["retry-scheduled"] * processes.MAX_RETRIES + ["retries-exhausted"])
        self.assertEqual(view["retries"], 0)
        self.assertEqual(view["kpis"]["failed"], processes.MAX_RETRIES + 1)

    def test_a_manual_failure_does_not_schedule_retries(self) -> None:
        def broken(ctx: dict[str, Any]) -> str:
            raise RuntimeError("down")
        kept = processes.HANDLERS[processes.MORNING]
        processes.HANDLERS[processes.MORNING] = [("refresh", "x", broken)]
        self.addCleanup(processes.HANDLERS.__setitem__, processes.MORNING, kept)
        before = processes.get(processes.MORNING)["nextRunAt"]
        self.assertEqual(processes.run(processes.MORNING, "manual")["status"], "failed")
        view = processes.get(processes.MORNING)
        self.assertEqual((view["adaptations"], view.get("retries", 0)), ([], 0))
        self.assertEqual(view["nextRunAt"], before)

    def test_reuse_and_a_recreated_thread_are_recorded_as_adaptations(self) -> None:
        from board import morning_report
        morning_report.generate(now=utc(2027, 1, 1, 8, 0), scheduled=True)
        tid = processes.run(processes.MORNING, "schedule", now_s=utc(2027, 1, 1, 8, 1))["thread"]
        with store.lock:
            del store.state["threads"][tid]
        processes.run(processes.MORNING, "manual", now_s=utc(2027, 1, 1, 9))
        kinds = [a["kind"] for a in processes.history(processes.MORNING)["adaptations"]]
        self.assertEqual(kinds, ["reused-report", "thread-recreated"])
        self.assertEqual(processes.history(processes.MORNING)["runs"][0]["stations"][0]["note"],
                         "reused the plugin's report")


class Scheduler(Isolated):
    def test_a_due_slot_runs_once_and_a_missed_stretch_catches_up_once(self) -> None:
        start = utc(2027, 1, 1, 7, 0)
        processes.update(processes.MORNING, {"schedule": {"daily": "08:00", "tz": "utc"}})
        with processes._lock:
            data = processes._read()
            data["processes"][processes.MORNING]["nextRunAt"] = processes._stamp(processes.next_run(
                data["processes"][processes.MORNING]["schedule"], start))
            processes._write(data)
        self.assertEqual(processes.tick(utc(2027, 1, 1, 7, 59), background=False), [])
        self.assertEqual(processes.tick(utc(2027, 1, 1, 8, 0, 3), background=False), [processes.MORNING])
        self.assertEqual(processes.tick(utc(2027, 1, 1, 8, 0, 6), background=False), [], "the same slot never runs twice")
        self.assertEqual(processes.get(processes.MORNING)["nextRunAt"], "2027-01-02T08:00:00Z")
        # the board was down for three mornings: one catch-up run, and the next slot is after now
        self.assertEqual(processes.tick(utc(2027, 1, 5, 9, 30), background=False), [processes.MORNING])
        view = processes.get(processes.MORNING)
        self.assertEqual((view["runCount"], view["nextRunAt"]), (2, "2027-01-06T08:00:00Z"))
        self.assertEqual([r["trigger"] for r in view["runs"]], ["schedule", "schedule"])
        self.assertEqual(len(self.process_threads()), 1)

    def test_a_slot_that_is_running_is_not_started_again(self) -> None:
        slot = processes.get(processes.MORNING)["nextRunAt"]
        with processes._lock:
            processes._running.add((processes.MORNING, slot))
        try:
            self.assertEqual(processes.tick(store.ts(slot) + 1, background=False), [])
            self.assertEqual(processes.run(processes.MORNING, "schedule", now_s=store.ts(slot) + 1, slot=slot),
                             {"skipped": True, "slot": slot})
        finally:
            with processes._lock:
                processes._running.discard((processes.MORNING, slot))
        self.assertEqual(self.process_threads(), [])

    def test_the_built_in_follows_the_report_hour_in_local_time(self) -> None:
        view = processes.get(processes.MORNING)
        self.assertEqual((view["schedule"], view["builtin"], view["handler"]),
                         ({"daily": "08:00", "tz": "local"}, True, "morning-report"))

    def test_a_disabled_process_does_not_run_and_reenabling_moves_its_slot_forward(self) -> None:
        processes.update(processes.MORNING, {"enabled": False})
        self.assertEqual(processes.tick(utc(2099, 1, 1), background=False), [])
        view = processes.update(processes.MORNING, {"enabled": True, "schedule": {"cron": "0 6 * * *"}})
        self.assertEqual(view["schedulePlain"], "cron 0 6 * * * (UTC)")
        self.assertGreater(processes.next_run(view["schedule"], 0), 0)
        self.assertEqual(view["runCount"], 0)

    def test_two_processes_keep_two_threads(self) -> None:
        processes.create({"id": "evening-report", "schedule": {"daily": "20:00"}})
        a = processes.run(processes.MORNING, now_s=utc(2027, 1, 1, 8))["thread"]
        b = processes.run("evening-report", now_s=utc(2027, 1, 1, 20))["thread"]
        self.assertNotEqual(a, b)
        self.assertEqual(sorted(self.process_threads()), sorted([a, b]))


def _http(port: int, method: str, path: str, body: dict[str, Any] | None = None, *, cookie: bool = True,
          origin: bool = True) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    headers = {"Host": f"127.0.0.1:{port}"}
    if cookie:
        headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
    if origin:
        headers["Origin"] = f"http://127.0.0.1:{port}"
    raw = None if body is None else json.dumps(body).encode()
    if raw is not None:
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", "replace")
        return resp.status, (json.loads(text) if text else {})
    finally:
        conn.close()


class Api(Isolated):
    def setUp(self) -> None:
        super().setUp()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        self.port = self.srv.server_port
        self._hosts, self._origins = web.HOSTS, web.ORIGINS
        web.HOSTS = {f"127.0.0.1:{self.port}"}
        web.ORIGINS = {f"http://127.0.0.1:{self.port}"}
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=3)
        web.HOSTS, web.ORIGINS = self._hosts, self._origins
        super().tearDown()

    def test_crud_run_and_ack_over_http(self) -> None:
        st, got = _http(self.port, "GET", "/api/processes")
        self.assertEqual(st, 200)
        self.assertEqual([p["id"] for p in got["processes"]], ["morning-report"])
        self.assertEqual(got["processes"][0]["deepLink"], "#app/stats/morning-report")
        self.assertTrue((self.dir / "processes.json").is_file())

        st, got = _http(self.port, "POST", "/api/processes/morning-report/run", {})
        self.assertEqual(st, 200, got)
        tid = got["run"]["thread"]
        self.assertEqual((got["run"]["n"], got["run"]["trigger"], got["process"]["thread"]), (1, "manual", tid))
        st, got = _http(self.port, "POST", "/api/processes/morning-report/run", {})
        self.assertEqual((st, got["run"]["thread"], got["run"]["n"]), (200, tid, 2))
        self.assertEqual(self.process_threads(), [tid])

        st, rep = _http(self.port, "GET", "/api/processes/morning-report/report")
        self.assertEqual(st, 200)
        self.assertEqual((rep["snapshot"]["run"], rep["snapshot"]["thread"]), (2, tid))
        self.assertIn("decision point", rep["snapshot"]["summary"])
        self.assertEqual(set(rep["snapshot"]["counts"]) >= {"merged", "not_merged", "stale", "decision_points"}, True)

        st, got = _http(self.port, "POST", "/api/processes/morning-report/ack", {})
        self.assertEqual((st, got["thread"]), (200, tid))
        st, hist = _http(self.port, "GET", "/api/processes/morning-report/runs")
        self.assertEqual((st, hist["routeId"], [r["n"] for r in hist["runs"]]), (200, "R-morning-report", [1, 2]))
        self.assertEqual(hist["runs"][-1]["stations"][-1], {**hist["runs"][-1]["stations"][-1], "status": "ok"})
        self.assertEqual(hist["kpis"]["ackRate"], 0.5)
        st, got = _http(self.port, "GET", "/api/processes")
        self.assertEqual([x["id"] for x in got["processes"][0]["stations"]], ["refresh", "summarize", "dispatch", "deliver"])
        with store.lock:
            self.assertEqual(store.state["threads"][tid]["status"], "done")

        st, got = _http(self.port, "POST", "/api/processes",
                        {"id": "weekly-digest", "title": "weekly digest", "schedule": {"cron": "0 9 * * 1"}})
        self.assertEqual(st, 201, got)
        self.assertEqual((got["process"]["deepLink"], got["process"]["schedulePlain"]),
                         ("#app/stats/morning-report", "cron 0 9 * * 1 (UTC)"))
        st, _ = _http(self.port, "POST", "/api/processes", {"id": "weekly-digest"})
        self.assertEqual(st, 409)
        st, got = _http(self.port, "PATCH", "/api/processes/weekly-digest",
                        {"schedule": {"daily": "07:15"}, "enabled": False, "deep_link": "#app/stats"})
        self.assertEqual(st, 200, got)
        self.assertEqual((got["process"]["schedule"], got["process"]["enabled"], got["process"]["deepLink"]),
                         ({"daily": "07:15", "tz": "utc"}, False, "#app/stats"))
        st, got = _http(self.port, "GET", "/api/processes/weekly-digest")
        self.assertEqual((st, got["process"]["enabled"], got["snapshot"]), (200, False, None))

    def test_refusals(self) -> None:
        self.assertEqual(_http(self.port, "POST", "/api/processes/morning-report/run", {}, cookie=False)[0], 403)
        self.assertEqual(_http(self.port, "POST", "/api/processes/morning-report/run", {}, origin=False)[0], 403)
        self.assertEqual(_http(self.port, "PATCH", "/api/processes/morning-report", {"enabled": False}, cookie=False)[0], 403)
        self.assertIn(_http(self.port, "GET", "/api/processes", cookie=False)[0], (401, 403))
        self.assertEqual(_http(self.port, "POST", "/api/processes/nope/run", {})[0], 404)
        self.assertEqual(_http(self.port, "PATCH", "/api/processes/nope", {"enabled": True})[0], 404)
        self.assertEqual(_http(self.port, "POST", "/api/processes/morning-report/ack", {})[0], 400, "nothing ran yet")
        self.assertEqual(_http(self.port, "POST", "/api/processes", {"id": "Bad Id"})[0], 400)
        self.assertEqual(_http(self.port, "POST", "/api/processes", {"id": "x", "deep_link": "javascript:1"})[0], 400)
        self.assertEqual(_http(self.port, "PATCH", "/api/processes/morning-report", {"schedule": {"daily": "9"}})[0], 400)
        self.assertEqual(_http(self.port, "PATCH", "/api/processes/morning-report", {"handler": "x"})[0], 400)
        self.assertEqual(_http(self.port, "PATCH", "/api/send", {"text": "x"})[0], 405)
        self.assertEqual(_http(self.port, "PATCH", "/api/processes/morning-report/run", {})[0], 405)
        self.assertEqual(_http(self.port, "GET", "/api/processes/morning-report/run")[0], 405)
        self.assertEqual(self.process_threads(), [])


if __name__ == "__main__":
    unittest.main()

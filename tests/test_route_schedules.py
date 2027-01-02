"""Scheduled routes (board/routes.py): one persistent thread per route, its schedule (daily / cron), the
watch that runs each due slot once, the built-in morning report, deep app links on its button, and the HTTP API
(GET/POST /api/routes, POST /api/routes/<key>/run and /ack, PATCH /api/routes/<key>) on a live server."""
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
import time
import unittest
from http.server import ThreadingHTTPServer
from typing import Any

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-routes-"))
# Mutation workers may supply an outer data folder. Keep snapshots inside this test run.
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_SETTINGS"] = str(TMP / "board-settings.json")
os.environ["BOARD_DOTENV"] = "0"
(TMP / "data").mkdir(parents=True, exist_ok=True)
HERE = pathlib.Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from board import config, routes, settle, store, web


def utc(*a: int) -> float:
    return datetime.datetime(*a, tzinfo=datetime.UTC).timestamp()


class Isolated(unittest.TestCase):
    """Each test gets its own routes.json and removes the threads and messages it made."""

    def setUp(self) -> None:
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="board-route-", dir=TMP))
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

    def route_threads(self) -> list[str]:
        with store.lock:
            return [tid for tid, t in store.state["threads"].items() if t.get("kind") == "route"]


class Schedules(unittest.TestCase):
    def test_daily_slot_is_the_next_time_of_day_in_utc(self) -> None:
        sch = routes.check_schedule({"daily": "08:00"})
        self.assertEqual(sch, {"daily": "08:00", "tz": "utc"})
        self.assertEqual(routes.next_run(sch, utc(2027, 1, 1, 7, 59)), utc(2027, 1, 1, 8, 0))
        self.assertEqual(routes.next_run(sch, utc(2027, 1, 1, 8, 0)), utc(2027, 1, 2, 8, 0))
        self.assertEqual(routes.next_run(sch, utc(2027, 12, 31, 9, 0)), utc(2028, 1, 1, 8, 0))

    def test_cron_weekdays_steps_and_lists(self) -> None:
        weekdays = routes.check_schedule({"cron": "30  6 * * 1-5"})
        self.assertEqual(weekdays["cron"], "30 6 * * 1-5")
        # 2027-01-01 is a Friday: the next weekday 06:30 after Friday 07:00 is Monday the 4th
        self.assertEqual(routes.next_run(weekdays, utc(2027, 1, 1, 7, 0)), utc(2027, 1, 4, 6, 30))
        every15 = routes.check_schedule({"cron": "*/15 * * * *"})
        self.assertEqual(routes.next_run(every15, utc(2027, 1, 1, 7, 1)), utc(2027, 1, 1, 7, 15))
        sunday = routes.check_schedule({"cron": "0 8,20 * * 7"})
        self.assertEqual(routes.next_run(sunday, utc(2027, 1, 1, 0, 0)), utc(2027, 1, 3, 8, 0))
        self.assertEqual(routes.next_run(sunday, utc(2027, 1, 3, 8, 0)), utc(2027, 1, 3, 20, 0))

    def test_cron_explicit_step_and_calendar_boundaries(self) -> None:
        for step in range(1, 61):
            self.assertEqual(routes.parse_cron(f"5/{step} * * * *")[0], frozenset(range(5, 60, step)))
        self.assertEqual(routes.parse_cron("5 * * * *")[0], {5})
        # The non-leap century makes this interval eight years long.
        self.assertEqual(routes.next_run({"cron": "0 0 29 2 *"}, utc(2096, 2, 29)), utc(2104, 2, 29))
        self.assertEqual(routes.next_run({"cron": "0 0 */2 * 1"}, utc(2027, 1, 1)), utc(2027, 1, 11))
        self.assertEqual(routes.next_run({"cron": "0 0 13 * 1"}, utc(2027, 1, 11)), utc(2027, 1, 13))

    def test_bad_schedules_are_refused_with_a_reason(self) -> None:
        for field, reason in (("²", "bad cron field"), ("*/²", "bad cron step"), ("1-²", "bad cron range")):
            with self.subTest(field=field), self.assertRaisesRegex(routes.RouteError, reason):
                routes.check_schedule({"cron": f"{field} * * * *"})
        for bad in ({"daily": "08:00\n"}, {"cron": "9" * 5000 + " * * * *"}, {"daily": "8am"},
                    {"daily": "24:00"}, {"cron": "0 8 * *"}, {"cron": "61 * * * *"},
                    {"daily": "08:00", "cron": "0 8 * * *"}, {}, {"daily": "08:00", "tz": "mars"}, "daily", {"cron": "0 0 31 2 *"}):
            with self.subTest(bad=bad), self.assertRaises(routes.RouteError):
                sch = routes.check_schedule(bad)
                routes.next_run(sch, utc(2027, 1, 1))


class LocalTime(unittest.TestCase):
    """A local schedule keeps its wall-clock time across a daylight saving change (08:00 stays 08:00)."""

    def setUp(self) -> None:
        if not hasattr(time, "tzset"):
            self.skipTest("time.tzset is not available on this platform")
        self._tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()

    def tearDown(self) -> None:
        if self._tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._tz
        time.tzset()

    def test_nonexistent_wall_minutes_are_skipped(self) -> None:
        for spec in ({"daily": "02:30"}, {"cron": "30 2 * * *"}):
            self.assertEqual(routes.next_run(dict(spec, tz="local"), utc(2027, 3, 14, 6, 59)),
                             utc(2027, 3, 15, 6, 30))
        self.assertEqual(routes.next_run({"cron": "30 2,3 * * *", "tz": "local"}, utc(2027, 3, 14, 6)),
                         utc(2027, 3, 14, 7, 30))

    def test_repeated_wall_minutes_run_once_and_never_schedule_in_the_past(self) -> None:
        for spec in ({"daily": "01:30"}, {"cron": "30 1 * * *"}):
            local = dict(spec, tz="local")
            first = routes.next_run(local, utc(2027, 11, 7, 5))
            self.assertEqual(first, utc(2027, 11, 7, 5, 30))
            for after in (first, utc(2027, 11, 7, 6, 10)):
                self.assertEqual(routes.next_run(local, after), utc(2027, 11, 8, 6, 30))
        self.assertEqual(routes.next_run({"cron": "* * * * *", "tz": "local"}, utc(2027, 11, 7, 6, 10)),
                         utc(2027, 11, 7, 7))

    def test_daily_local_slot_keeps_its_hour_across_spring_and_fall_changes(self) -> None:
        sch = routes.check_schedule({"daily": "08:00", "tz": "local"})
        spring = routes.next_run(sch, datetime.datetime(2027, 3, 13, 12, 0).timestamp())   # DST starts 14 Mar 2027
        self.assertEqual(datetime.datetime.fromtimestamp(spring), datetime.datetime(2027, 3, 14, 8, 0))
        self.assertEqual(spring, utc(2027, 3, 14, 12, 0), "08:00 EDT is 12:00 UTC")
        fall = routes.next_run(sch, datetime.datetime(2027, 11, 6, 12, 0).timestamp())     # DST ends 7 Nov 2027
        self.assertEqual(datetime.datetime.fromtimestamp(fall), datetime.datetime(2027, 11, 7, 8, 0))
        self.assertEqual(fall, utc(2027, 11, 7, 13, 0), "08:00 EST is 13:00 UTC")

    def test_cron_local_slot_keeps_its_hour_across_the_change(self) -> None:
        sch = routes.check_schedule({"cron": "30 7 * * *", "tz": "local"})
        got = routes.next_run(sch, datetime.datetime(2027, 3, 13, 9, 0).timestamp())
        self.assertEqual(datetime.datetime.fromtimestamp(got), datetime.datetime(2027, 3, 14, 7, 30))


class DeepLinks(unittest.TestCase):
    def test_only_plugin_links_pass(self) -> None:
        for good in ("#plugin/stats/morning-report", "#plugin/stats", "#plugin/routes"):
            self.assertEqual(routes.check_deep_link(good), good)
        self.assertEqual(routes.check_deep_link("#app/stats/morning-report"), "#plugin/stats/morning-report",
                         "an older app link is the same plugin link")
        for kept in ("#app/settings/appearance", "#app/threads/need", "#app/boards"):
            self.assertEqual(routes.check_deep_link(kept), kept, "an app link other than the stats stays as it is")
        for bad in ("javascript:alert(1)", "#plugin/../x", "https://example.invalid/#plugin/stats",
                    "#plugin/stats/routes\n", "#app/stats/routes\n", "#plugin/Stats/x", "#T12", "#plugin/stats/morning report", "#stats/morning-report", 7,
                    "#plugin/stats\n", "#plugin/stats/morning-report\n"):
            with self.subTest(bad=bad), self.assertRaises(routes.RouteError):
                routes.check_deep_link(bad)


class ExactValidation(unittest.TestCase):
    def test_a_trailing_newline_never_slips_past_the_checks(self) -> None:
        for bad in ({"daily": "08:00\n"}, {"daily": "08:00\n", "tz": "local"}):
            with self.subTest(bad=bad), self.assertRaises(routes.RouteError):
                routes.check_schedule(bad)
        with self.assertRaises(routes.RouteError):
            routes.create_route({"id": "nightly\n", "schedule": {"daily": "08:00"}, "deep_link": "#plugin/stats\n"})


class ConcurrentRunNow(Isolated):
    def test_a_second_run_now_while_one_runs_is_refused_and_posts_nothing(self) -> None:
        entered, release = threading.Event(), threading.Event()
        kept = routes.HANDLERS[routes.MORNING]

        def slow(ctx: dict[str, Any]) -> str:
            entered.set()
            release.wait(10)
            return kept[0][2](ctx)
        routes.HANDLERS[routes.MORNING] = [("refresh", kept[0][1], slow), kept[1]]
        self.addCleanup(routes.HANDLERS.__setitem__, routes.MORNING, kept)
        out: list[dict[str, Any]] = []
        first = threading.Thread(target=lambda: out.append(routes.run_route(routes.MORNING, "manual",
                                                                            now_s=utc(2027, 1, 1, 8))))
        first.start()
        self.assertTrue(entered.wait(10))
        try:
            with self.assertRaises(routes.RouteError):
                routes.run_route(routes.MORNING, "manual", now_s=utc(2027, 1, 1, 8))
        finally:
            release.set()
            first.join(20)
        self.assertEqual(len(out), 1)
        view = routes.get_route(routes.MORNING)
        self.assertEqual(view["runCount"], 1, "only the first run was recorded")
        with store.lock:
            posted = [m for m in store.state["messages"] if m.get("thread") == out[0]["thread"]]
        self.assertEqual(len(posted), 1)
        routes.run_route(routes.MORNING, "manual", now_s=utc(2027, 1, 1, 9))   # free again once it finished
        self.assertEqual(routes.get_route(routes.MORNING)["runCount"], 2)


class PersistentThread(Isolated):
    def test_every_run_lands_on_the_same_thread_and_the_ack_settles_it(self) -> None:
        first = routes.run_route(routes.MORNING, "manual", now_s=utc(2027, 1, 1, 8, 0))
        tid = first["thread"]
        self.assertEqual(self.route_threads(), [tid])
        with store.lock:
            t = dict(store.state["threads"][tid])
        self.assertEqual((t["status"], t["kind"], t["driver"], t["routeKey"]), ("need", "route", "route", "morning-report"))
        self.assertEqual(t["options"], [{"label": "view report", "text": "view report", "rec": True,
                                         "route": "morning-report", "deep_link": "#plugin/stats/morning-report"}])
        self.assertIn("decision point", t["needs"])
        # the decider leaves it alone: it settles by its own ack, not by the routine settle sweep
        with store.lock:
            self.assertEqual(settle.classify(tid, store.state["threads"][tid], store.state["messages"], []), "")

        acked = routes.ack_route(routes.MORNING)
        self.assertEqual((acked["thread"], acked["run"]), (tid, 1))
        with store.lock:
            self.assertEqual((store.state["threads"][tid]["status"], store.state["threads"][tid]["options"]), ("done", []))

        second = routes.run_route(routes.MORNING, "schedule", now_s=utc(2027, 1, 2, 8, 0))
        self.assertEqual(second["thread"], tid, "the train route keeps its one thread id")
        self.assertEqual(self.route_threads(), [tid], "no second, orphan thread")
        with store.lock:
            self.assertEqual(store.state["threads"][tid]["status"], "need")
            runs = [m for m in store.state["messages"] if m.get("thread") == tid]
        self.assertEqual([m["routeRun"] for m in runs], [1, 2])
        self.assertTrue(all(m["state"] == "answered" and isinstance(m["summary"], str) for m in runs))
        self.assertEqual(runs[1]["text"], "morning report · run 2 (schedule)")
        view = routes.get_route(routes.MORNING)
        self.assertEqual((view["runCount"], view["thread"], view["lastRun"]["acked"]), (2, tid, False))
        self.assertTrue(view["runs"][0]["acked"])

    def test_a_removed_thread_is_made_again_and_remembered(self) -> None:
        tid = routes.run_route(routes.MORNING, now_s=utc(2027, 1, 1, 8))["thread"]
        with store.lock:
            del store.state["threads"][tid]
        again = routes.run_route(routes.MORNING, now_s=utc(2027, 1, 1, 9))["thread"]
        self.assertNotEqual(again, tid)
        self.assertEqual(routes.get_route(routes.MORNING)["thread"], again)
        self.assertEqual(self.route_threads(), [again])

    def test_the_run_refreshes_the_multi_layer_morning_report(self) -> None:
        from board import morning_report
        now = utc(2027, 1, 1, 8)
        stamp = routes._stamp(now - 3600)
        with store.lock:
            store.state["threads"]["T9001"] = {"id": "T9001", "title": "fix the login", "status": "need",
                                               "pr": {"repo": "acme/app", "number": 7, "state": "open"},
                                               "created": stamp, "updated": stamp}
        rec = routes.run_route(routes.MORNING, "manual", now_s=now)
        kept = morning_report.load_data()["latest"]
        self.assertEqual(kept["generatedAt"], routes._stamp(now), "the report itself was made fresh")
        snap = routes.snapshot(routes.MORNING)
        self.assertEqual((snap["run"], snap["thread"], snap["generatedAt"]), (1, rec["thread"], kept["generatedAt"]))
        self.assertEqual(snap["counts"]["decision_points"], kept["counts"]["decision_points"])
        self.assertEqual(rec["summary"], snap["summary"])
        self.assertTrue(snap["summary"].startswith(f"{kept['counts']['decision_points']} decision point"))
        self.assertNotIn("last_report_date", morning_report.load_data(), "a manual run leaves the daily report alone")

    def test_a_scheduled_run_reuses_the_plugins_fresh_report_and_marks_the_day(self) -> None:
        from board import morning_report
        made = morning_report.generate(now=utc(2027, 1, 1, 8, 0), scheduled=True)
        routes.run_route(routes.MORNING, "schedule", now_s=utc(2027, 1, 1, 8, 2))
        data = morning_report.load_data()
        self.assertEqual(data["latest"]["generatedAt"], made["generatedAt"], "made minutes ago: not made twice")
        self.assertEqual(data["last_report_date"], made["date"])
        self.assertEqual(morning_report.maybe_generate_scheduled(utc(2027, 1, 1, 9))["generated"], False)


class Route(Isolated):
    """A scheduled route: a permanent id, ordered stations, and per-run dispatch, delivery and KPI feedback."""

    def test_route_id_and_stations_are_first_class_and_permanent(self) -> None:
        view = routes.get_route(routes.MORNING)
        self.assertEqual(view["routeId"], "R-morning-report")
        self.assertEqual([st["id"] for st in view["stations"]], ["refresh", "summarize", "dispatch", "deliver"])
        routes.update_route(routes.MORNING, {"title": "daily digest", "schedule": {"cron": "0 6 * * 1-5"}})
        self.assertEqual(routes.get_route(routes.MORNING)["routeId"], "R-morning-report", "the id outlives a rename")
        self.assertEqual(routes.create_route({"id": "night-check"})["routeId"], "R-night-check")

    def test_a_board_from_before_routes_keeps_its_route_thread_and_gets_plugin_links(self) -> None:
        (self.dir / "processes.json").write_text(json.dumps({"processes": {"morning-report": {
            "id": "morning-report", "title": "morning report", "handler": "morning-report", "builtin": True,
            "enabled": True, "schedule": {"daily": "08:00", "tz": "utc"}, "deepLink": "#app/stats/morning-report",
            "thread": "T77", "runs": [{"n": 4, "at": "2026-12-31T08:00:00Z", "trigger": "schedule", "summary": "x"}],
            "runCount": 4, "nextRunAt": "2027-01-01T08:00:00Z", "lastSlot": ""}}, "snapshots": {}}), encoding="utf-8")
        with store.lock:
            store.state["threads"]["T77"] = {"id": "T77", "title": "morning report", "status": "done", "kind": "process",
                                             "driver": "process", "processId": "morning-report"}
            self.assertEqual(settle.classify("T77", store.state["threads"]["T77"], [], [], tab="need"), "")
        view = routes.get_route(routes.MORNING)
        self.assertEqual((view["routeId"], view["thread"], view["runCount"], view["deepLink"]),
                         ("R-morning-report", "T77", 4, "#plugin/stats/morning-report"))
        routes.update_route(routes.MORNING, {"title": "morning report"})
        self.assertTrue((self.dir / "routes.json").is_file(), "the next write keeps it under routes.json")
        self.assertIn("morning-report", json.loads((self.dir / "routes.json").read_text(encoding="utf-8"))["routes"])
        self.assertEqual(routes.run_route(routes.MORNING, "manual", now_s=utc(2027, 1, 1, 9))["thread"], "T77")
        with store.lock:
            t = dict(store.state["threads"]["T77"])
        self.assertEqual((t["kind"], t["driver"], t["routeKey"], t["routeId"], "processId" in t),
                         ("route", "route", "morning-report", "R-morning-report", False))
        self.assertEqual(self.route_threads(), ["T77"], "the same thread, not a new one")

    def test_a_run_records_every_station_in_order_and_the_open_closes_delivery(self) -> None:
        rec = routes.run_route(routes.MORNING, "manual", now_s=utc(2027, 1, 1, 8))
        self.assertEqual(rec["status"], "ok")
        self.assertEqual([(st["id"], st["status"]) for st in rec["stations"]],
                         [("refresh", "ok"), ("summarize", "ok"), ("dispatch", "ok"), ("deliver", "waiting")])
        self.assertEqual(rec["stations"][0]["note"], "made a fresh report")
        self.assertEqual(rec["stations"][2]["note"], rec["thread"])
        self.assertTrue(all(isinstance(st["ms"], int) for st in rec["stations"][:3]))
        with store.lock:
            self.assertEqual(store.state["threads"][rec["thread"]]["routeId"], "R-morning-report")
        k = routes.get_route(routes.MORNING)["kpis"]
        self.assertEqual((k["runs"], k["ok"], k["failed"], k["successRate"], k["ackRate"]), (1, 1, 0, 1.0, 0.0))
        routes.ack_route(routes.MORNING)
        last = routes.history(routes.MORNING)["runs"][-1]
        self.assertEqual(last["stations"][-1]["status"], "ok")
        k = routes.get_route(routes.MORNING)["kpis"]
        self.assertEqual(k["ackRate"], 1.0)
        self.assertIsInstance(k["meanAckS"], int)
        self.assertEqual(set(k["stationMeanMs"]), {"refresh", "summarize", "dispatch"})

    def test_a_failed_station_stops_the_run_and_a_scheduled_failure_adapts_with_retries(self) -> None:
        def broken(ctx: dict[str, Any]) -> str:
            raise ConnectionError("the ledger did not answer")
        kept = routes.HANDLERS[routes.MORNING]
        routes.HANDLERS[routes.MORNING] = [("refresh", kept[0][1], broken), kept[1]]
        self.addCleanup(routes.HANDLERS.__setitem__, routes.MORNING, kept)
        routes.update_route(routes.MORNING, {"schedule": {"daily": "08:00", "tz": "utc"}})
        with routes._lock:
            data = routes._read()
            data["routes"][routes.MORNING]["nextRunAt"] = "2027-01-01T08:00:00Z"
            routes._write(data)
        self.assertEqual(routes.tick(utc(2027, 1, 1, 8, 0), background=False), [routes.MORNING])
        view = routes.get_route(routes.MORNING)
        last = view["lastRun"]
        self.assertEqual(last["status"], "failed")
        self.assertEqual([(st["id"], st["status"]) for st in last["stations"]],
                         [("refresh", "failed"), ("summarize", "skipped"), ("dispatch", "ok"), ("deliver", "waiting")])
        self.assertIn("ConnectionError: the ledger did not answer", last["stations"][0]["note"])
        with store.lock:
            t = dict(store.state["threads"][last["thread"]])
        self.assertEqual(t["status"], "need")
        self.assertTrue(t["needs"].startswith("run stopped at refresh"))
        self.assertEqual(t["options"][0]["deep_link"], "#plugin/stats/routes")
        # adaptation: tried again after 15 min, then 30, then 60; then back to the schedule
        self.assertEqual(view["nextRunAt"], "2027-01-01T08:15:00Z")
        self.assertEqual(view["adaptations"][-1]["kind"], "retry-scheduled")
        self.assertEqual(routes.tick(utc(2027, 1, 1, 8, 15), background=False), [routes.MORNING])
        self.assertEqual(routes.get_route(routes.MORNING)["lastRun"]["trigger"], "retry")
        self.assertEqual(routes.get_route(routes.MORNING)["nextRunAt"], "2027-01-01T08:45:00Z")
        routes.HANDLERS[routes.MORNING] = kept                 # the ledger is back: the retry succeeds
        self.assertEqual(routes.tick(utc(2027, 1, 1, 8, 46), background=False), [routes.MORNING])
        view = routes.get_route(routes.MORNING)
        self.assertEqual((view["lastRun"]["status"], view["lastRun"]["trigger"], view["retries"]), ("ok", "retry", 0))
        self.assertEqual(view["nextRunAt"], "2027-01-02T08:00:00Z")
        self.assertEqual(view["kpis"]["successRate"], round(1 / 3, 3))
        self.assertEqual(view["lastRun"]["thread"], last["thread"], "failures and the recovery share the route's thread")

    def test_retries_are_bounded(self) -> None:
        def broken(ctx: dict[str, Any]) -> str:
            raise RuntimeError("down")
        kept = routes.HANDLERS[routes.MORNING]
        routes.HANDLERS[routes.MORNING] = [("refresh", "x", broken)]
        self.addCleanup(routes.HANDLERS.__setitem__, routes.MORNING, kept)
        now = utc(2027, 1, 1, 8)
        for _ in range(routes.MAX_RETRIES + 1):
            routes.run_route(routes.MORNING, "retry" if routes.get_route(routes.MORNING).get("retries") else "schedule",
                          now_s=now)
            now += 7200
        view = routes.get_route(routes.MORNING)
        self.assertEqual([a["kind"] for a in view["adaptations"]],
                         ["retry-scheduled"] * routes.MAX_RETRIES + ["retries-exhausted"])
        self.assertEqual(view["retries"], 0)
        self.assertEqual(view["kpis"]["failed"], routes.MAX_RETRIES + 1)

    def test_a_manual_failure_does_not_schedule_retries(self) -> None:
        def broken(ctx: dict[str, Any]) -> str:
            raise RuntimeError("down")
        kept = routes.HANDLERS[routes.MORNING]
        routes.HANDLERS[routes.MORNING] = [("refresh", "x", broken)]
        self.addCleanup(routes.HANDLERS.__setitem__, routes.MORNING, kept)
        before = routes.get_route(routes.MORNING)["nextRunAt"]
        self.assertEqual(routes.run_route(routes.MORNING, "manual")["status"], "failed")
        view = routes.get_route(routes.MORNING)
        self.assertEqual((view["adaptations"], view.get("retries", 0)), ([], 0))
        self.assertEqual(view["nextRunAt"], before)

    def test_reuse_and_a_recreated_thread_are_recorded_as_adaptations(self) -> None:
        from board import morning_report
        morning_report.generate(now=utc(2027, 1, 1, 8, 0), scheduled=True)
        tid = routes.run_route(routes.MORNING, "schedule", now_s=utc(2027, 1, 1, 8, 1))["thread"]
        with store.lock:
            del store.state["threads"][tid]
        routes.run_route(routes.MORNING, "manual", now_s=utc(2027, 1, 1, 9))
        kinds = [a["kind"] for a in routes.history(routes.MORNING)["adaptations"]]
        self.assertEqual(kinds, ["reused-report", "thread-recreated"])
        self.assertEqual(routes.history(routes.MORNING)["runs"][0]["stations"][0]["note"],
                         "reused the plugin's report")


class Robustness(Isolated):
    """The routes file is never written over when it can't be read; the route thread is not ORCH's to move; the built-in
    follows the report hour setting unless its schedule was set by hand."""

    def test_a_damaged_routes_file_is_kept_as_it_is_and_the_thread_id_survives(self) -> None:
        tid = routes.run_route(routes.MORNING, "manual", now_s=utc(2027, 1, 1, 8))["thread"]
        routes.create_route({"id": "night-check"})
        f = self.dir / "routes.json"
        good = f.read_bytes()
        damaged = good[:-5]                                   # truncated, as by a crash or a bad hand edit
        f.write_bytes(damaged)
        with self.assertRaises(routes.RoutesFileError):
            routes.list_routes()
        self.assertEqual(routes.tick(utc(2099, 1, 1), background=False), [], "the watch runs nothing on a damaged file")
        with self.assertRaises(routes.RoutesFileError):
            routes.run_route(routes.MORNING, "manual")
        self.assertEqual(f.read_bytes(), damaged, "nothing was seeded or written over the damaged file")
        self.assertEqual(self.route_threads(), [tid], "no new thread was made")
        f.write_bytes(good)                                   # repaired: everything is back, the same thread
        self.assertEqual([r["id"] for r in routes.list_routes()], ["morning-report", "night-check"])
        self.assertEqual(routes.get_route(routes.MORNING)["thread"], tid)
        self.assertEqual(routes.run_route(routes.MORNING, "manual", now_s=utc(2027, 1, 2, 8))["thread"], tid)

    def test_a_file_that_is_not_a_routes_file_is_kept_too(self) -> None:
        f = self.dir / "routes.json"
        for bad in ("[1, 2]", '{"routes": "x"}'):
            f.write_text(bad, encoding="utf-8")
            with self.subTest(bad=bad), self.assertRaises(routes.RoutesFileError):
                routes.get_route(routes.MORNING)
            self.assertEqual(f.read_text(encoding="utf-8"), bad)

    def test_orchs_review_round_leaves_the_route_thread_alone(self) -> None:
        from board import rounds
        tid = routes.run_route(routes.MORNING, "manual", now_s=utc(2027, 1, 1, 8))["thread"]
        with store.lock:
            t = store.state["threads"][tid]
            self.assertIsNone(rounds.thread_items(tid, t, time.time()))
            t["status"] = "working"                           # even a row left "working" is not an idle-working item
            self.assertFalse(rounds.idle_working(tid, t, time.time() + 86400))
            self.assertIsNone(rounds.thread_items(tid, t, time.time() + 86400))
            t["status"] = "need"
        self.assertNotIn(tid, [a["thread"] for a in rounds.attention()])

    def _report_hour(self, hour: int | None) -> None:
        f = config.SETTINGS_FILE
        was = f.read_text(encoding="utf-8") if f.exists() else None
        self.addCleanup(lambda: f.write_text(was, encoding="utf-8") if was is not None else f.unlink(missing_ok=True))
        cur = json.loads(was) if was else {}
        if hour is None:
            cur.pop("morning_report_hour", None)
        else:
            cur["morning_report_hour"] = hour
        f.write_text(json.dumps(cur), encoding="utf-8")

    def test_the_built_in_follows_a_changed_report_hour(self) -> None:
        self._report_hour(8)
        self.assertEqual(routes.get_route(routes.MORNING)["schedule"], {"daily": "08:00", "tz": "local"})
        self._report_hour(10)
        view = routes.get_route(routes.MORNING)
        self.assertEqual(view["schedule"], {"daily": "10:00", "tz": "local"})
        self.assertEqual(datetime.datetime.fromtimestamp(store.ts(view["nextRunAt"])).strftime("%H:%M"), "10:00")
        self.assertEqual(view["adaptations"][-1]["kind"], "schedule-follows-setting")
        stored = json.loads((self.dir / "routes.json").read_text(encoding="utf-8"))["routes"]["morning-report"]
        self.assertEqual(stored["schedule"]["daily"], "10:00", "kept, not worked out again at every read")

    def test_a_schedule_set_by_hand_is_kept_when_the_report_hour_changes(self) -> None:
        self._report_hour(8)
        routes.update_route(routes.MORNING, {"schedule": {"cron": "15 7 * * 1-5", "tz": "local"}})
        self._report_hour(11)
        view = routes.get_route(routes.MORNING)
        self.assertEqual(view["schedule"], {"cron": "15 7 * * 1-5", "tz": "local"})
        self.assertNotIn("schedule-follows-setting", [a["kind"] for a in view["adaptations"]])


class Scheduler(Isolated):
    def test_on_fresh_data_the_built_in_slot_is_kept_and_comes_due(self) -> None:
        # nothing lists the routes first: the watch alone must find the seeded slot again, not a new one after "now"
        self.assertFalse((self.dir / "routes.json").exists())
        start = time.time()
        self.assertEqual(routes.tick(start, background=False), [])
        self.assertTrue((self.dir / "routes.json").is_file(), "the seed is written at once")
        slot = json.loads((self.dir / "routes.json").read_text(encoding="utf-8"))["routes"]["morning-report"]["nextRunAt"]
        self.assertEqual(routes.tick(store.ts(slot) - 1, background=False), [])
        self.assertEqual(routes.tick(store.ts(slot) + 1, background=False), ["morning-report"], "the first morning runs")
        nxt = routes.get_route(routes.MORNING)["nextRunAt"]
        self.assertGreater(store.ts(nxt), store.ts(slot))
        self.assertEqual(routes.tick(store.ts(nxt) + 1, background=False), ["morning-report"], "and the second")
        self.assertEqual(routes.get_route(routes.MORNING)["runCount"], 2)


    def test_a_due_slot_runs_once_and_a_missed_stretch_catches_up_once(self) -> None:
        start = utc(2027, 1, 1, 7, 0)
        routes.update_route(routes.MORNING, {"schedule": {"daily": "08:00", "tz": "utc"}})
        with routes._lock:
            data = routes._read()
            data["routes"][routes.MORNING]["nextRunAt"] = routes._stamp(routes.next_run(
                data["routes"][routes.MORNING]["schedule"], start))
            routes._write(data)
        self.assertEqual(routes.tick(utc(2027, 1, 1, 7, 59), background=False), [])
        self.assertEqual(routes.tick(utc(2027, 1, 1, 8, 0, 3), background=False), [routes.MORNING])
        self.assertEqual(routes.tick(utc(2027, 1, 1, 8, 0, 6), background=False), [], "the same slot never runs twice")
        self.assertEqual(routes.get_route(routes.MORNING)["nextRunAt"], "2027-01-02T08:00:00Z")
        # the board was down for three mornings: one catch-up run, and the next slot is after now
        self.assertEqual(routes.tick(utc(2027, 1, 5, 9, 30), background=False), [routes.MORNING])
        view = routes.get_route(routes.MORNING)
        self.assertEqual((view["runCount"], view["nextRunAt"]), (2, "2027-01-06T08:00:00Z"))
        self.assertEqual([r["trigger"] for r in view["runs"]], ["schedule", "schedule"])
        self.assertEqual(len(self.route_threads()), 1)

    def test_a_slot_that_is_running_is_not_started_again(self) -> None:
        slot = routes.get_route(routes.MORNING)["nextRunAt"]
        with routes._lock:
            routes._running.add((routes.MORNING, slot))
        try:
            self.assertEqual(routes.tick(store.ts(slot) + 1, background=False), [])
            self.assertEqual(routes.run_route(routes.MORNING, "schedule", now_s=store.ts(slot) + 1, slot=slot),
                             {"skipped": True, "slot": slot})
        finally:
            with routes._lock:
                routes._running.discard((routes.MORNING, slot))
        self.assertEqual(self.route_threads(), [])

    def test_the_built_in_follows_the_report_hour_in_local_time(self) -> None:
        view = routes.get_route(routes.MORNING)
        self.assertEqual((view["schedule"], view["builtin"], view["handler"]),
                         ({"daily": "08:00", "tz": "local"}, True, "morning-report"))

    def test_a_disabled_route_does_not_run_and_reenabling_moves_its_slot_forward(self) -> None:
        routes.update_route(routes.MORNING, {"enabled": False})
        self.assertEqual(routes.tick(utc(2099, 1, 1), background=False), [])
        view = routes.update_route(routes.MORNING, {"enabled": True, "schedule": {"cron": "0 6 * * *"}})
        self.assertEqual(view["schedulePlain"], "cron 0 6 * * * (UTC)")
        self.assertGreater(routes.next_run(view["schedule"], 0), 0)
        self.assertEqual(view["runCount"], 0)

    def test_two_routes_keep_two_threads(self) -> None:
        routes.create_route({"id": "evening-report", "schedule": {"daily": "20:00"}})
        a = routes.run_route(routes.MORNING, now_s=utc(2027, 1, 1, 8))["thread"]
        b = routes.run_route("evening-report", now_s=utc(2027, 1, 1, 20))["thread"]
        self.assertNotEqual(a, b)
        self.assertEqual(sorted(self.route_threads()), sorted([a, b]))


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
        st, got = _http(self.port, "GET", "/api/routes")
        self.assertEqual(st, 200)
        self.assertEqual([p["id"] for p in got["routes"]], ["morning-report"])
        self.assertEqual(got["routes"][0]["deepLink"], "#plugin/stats/morning-report")
        self.assertTrue((self.dir / "routes.json").is_file())

        st, got = _http(self.port, "POST", "/api/routes/morning-report/run", {})
        self.assertEqual(st, 200, got)
        tid = got["run"]["thread"]
        self.assertEqual((got["run"]["n"], got["run"]["trigger"], got["route"]["thread"]), (1, "manual", tid))
        st, got = _http(self.port, "POST", "/api/routes/morning-report/run", {})
        self.assertEqual((st, got["run"]["thread"], got["run"]["n"]), (200, tid, 2))
        self.assertEqual(self.route_threads(), [tid])

        st, rep = _http(self.port, "GET", "/api/routes/morning-report/report")
        self.assertEqual(st, 200)
        self.assertEqual((rep["snapshot"]["run"], rep["snapshot"]["thread"]), (2, tid))
        self.assertIn("decision point", rep["snapshot"]["summary"])
        self.assertEqual(set(rep["snapshot"]["counts"]) >= {"merged", "not_merged", "stale", "decision_points"}, True)

        st, got = _http(self.port, "POST", "/api/routes/morning-report/ack", {})
        self.assertEqual((st, got["thread"]), (200, tid))
        st, hist = _http(self.port, "GET", "/api/routes/morning-report/runs")
        self.assertEqual((st, hist["routeId"], [r["n"] for r in hist["runs"]]), (200, "R-morning-report", [1, 2]))
        self.assertEqual(hist["runs"][-1]["stations"][-1], {**hist["runs"][-1]["stations"][-1], "status": "ok"})
        self.assertEqual(hist["kpis"]["ackRate"], 0.5)
        st, got = _http(self.port, "GET", "/api/routes")
        self.assertEqual([x["id"] for x in got["routes"][0]["stations"]], ["refresh", "summarize", "dispatch", "deliver"])
        with store.lock:
            self.assertEqual(store.state["threads"][tid]["status"], "done")

        st, got = _http(self.port, "POST", "/api/routes",
                        {"id": "weekly-digest", "title": "weekly digest", "schedule": {"cron": "0 9 * * 1"}})
        self.assertEqual(st, 201, got)
        self.assertEqual((got["route"]["deepLink"], got["route"]["schedulePlain"]),
                         ("#plugin/stats/morning-report", "cron 0 9 * * 1 (UTC)"))
        st, _ = _http(self.port, "POST", "/api/routes", {"id": "weekly-digest"})
        self.assertEqual(st, 409)
        st, got = _http(self.port, "PATCH", "/api/routes/weekly-digest",
                        {"schedule": {"daily": "07:15"}, "enabled": False, "deep_link": "#plugin/stats"})
        self.assertEqual(st, 200, got)
        self.assertEqual((got["route"]["schedule"], got["route"]["enabled"], got["route"]["deepLink"]),
                         ({"daily": "07:15", "tz": "utc"}, False, "#plugin/stats"))
        st, got = _http(self.port, "GET", "/api/routes/weekly-digest")
        self.assertEqual((st, got["route"]["enabled"], got["snapshot"]), (200, False, None))

    def test_refusals(self) -> None:
        self.assertEqual(_http(self.port, "POST", "/api/routes/morning-report/run", {}, cookie=False)[0], 403)
        self.assertEqual(_http(self.port, "POST", "/api/routes/morning-report/run", {}, origin=False)[0], 403)
        self.assertEqual(_http(self.port, "PATCH", "/api/routes/morning-report", {"enabled": False}, cookie=False)[0], 403)
        self.assertIn(_http(self.port, "GET", "/api/routes", cookie=False)[0], (401, 403))
        self.assertEqual(_http(self.port, "POST", "/api/routes/nope/run", {})[0], 404)
        self.assertEqual(_http(self.port, "PATCH", "/api/routes/nope", {"enabled": True})[0], 404)
        self.assertEqual(_http(self.port, "POST", "/api/routes/morning-report/ack", {})[0], 400, "nothing ran yet")
        self.assertEqual(_http(self.port, "POST", "/api/routes", {"id": "Bad Id"})[0], 400)
        self.assertEqual(_http(self.port, "POST", "/api/routes", {"id": "x", "deep_link": "javascript:1"})[0], 400)
        self.assertEqual(_http(self.port, "PATCH", "/api/routes/morning-report", {"schedule": {"daily": "9"}})[0], 400)
        self.assertEqual(_http(self.port, "PATCH", "/api/routes/morning-report", {"handler": "x"})[0], 400)
        self.assertEqual(_http(self.port, "PATCH", "/api/send", {"text": "x"})[0], 405)
        self.assertEqual(_http(self.port, "PATCH", "/api/routes/morning-report/run", {})[0], 405)
        (self.dir / "routes.json").write_text("{broken", encoding="utf-8")
        st, got = _http(self.port, "GET", "/api/routes")
        self.assertEqual(st, 503)
        self.assertIn("kept as it is", got["error"])
        self.assertEqual(_http(self.port, "POST", "/api/routes/morning-report/run", {})[0], 503)
        self.assertEqual((self.dir / "routes.json").read_text(encoding="utf-8"), "{broken")
        self.assertEqual(_http(self.port, "GET", "/api/routes/morning-report/run")[0], 405)
        self.assertEqual(self.route_threads(), [])


if __name__ == "__main__":
    unittest.main()

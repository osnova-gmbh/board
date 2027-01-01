"""The morning PR management report (board/morning_report.py) on an isolated data folder: classification into merged,
retried & merged, not merged and stale; project tags and the ?tag= slice; the once-a-day schedule kept in
<DATA>/plugins/morning-pr-report/data.json; the four quick actions (merge, retry, close, snooze) with dry runs; the
built-in plugin; and the live HTTP routes with their auth."""
from __future__ import annotations

import contextlib
import http.client
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from typing import Any

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-morning-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_SETTINGS"] = str(TMP / "board-settings.json")
os.environ["BOARD_DOTENV"] = "0"
os.environ["BOARD_MORNING_GH"] = "0"
(TMP / "data").mkdir(parents=True, exist_ok=True)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import config, morning_report, plugins, store, web
from board.db import SqliteBoardStore
from board.plugins_builtin import MorningReportPlugin

assert config.DATA == TMP / "data", "tests must never touch the real data folder"

NOW = time.time()


def iso(hours_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - hours_ago * 3600))


GREEN = [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}]
RED = [{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}]


def seed_threads() -> dict[str, dict[str, Any]]:
    def pr(n: int, state: str, **extra: Any) -> dict[str, Any]:
        return {"repo": "acme/shop", "number": n, "pr": n, "state": state, "url": f"https://github.com/acme/shop/pull/{n}",
                "verified": True, **extra}
    base = {"goal": "g", "status": "need", "run": "idle", "driver": "board", "cwd": str(TMP)}
    return {
        "T1": {**base, "id": "T1", "title": "clean merge", "status": "done", "tags": ["web"], "updated": iso(3),
               "pr": pr(1, "MERGED", mergedAt=iso(2))},
        "T2": {**base, "id": "T2", "title": "merged after repairs", "status": "done", "tags": ["api"], "updated": iso(4),
               "pr": pr(2, "MERGED", mergedAt=iso(5))},
        "T3": {**base, "id": "T3", "title": "green and ready", "tags": ["web", "launch"], "updated": iso(1),
               "pr": pr(3, "OPEN", statusCheckRollup=GREEN, mergeable="MERGEABLE")},
        "T4": {**base, "id": "T4", "title": "red checks", "tags": ["api"], "updated": iso(2),
               "pr": pr(4, "OPEN", statusCheckRollup=RED)},
        "T5": {**base, "id": "T5", "title": "old open pr", "tags": ["web"], "updated": iso(60),
               "pr": pr(5, "OPEN", updatedAt=iso(60), statusCheckRollup=RED)},
        "T6": {**base, "id": "T6", "title": "forgotten thread", "tags": ["ops"], "updated": iso(48)},
        "T7": {**base, "id": "T7", "title": "merged last week", "status": "done", "updated": iso(200),
               "pr": pr(7, "MERGED", mergedAt=iso(200))},
        "T8": {**base, "id": "T8", "title": "fresh idle thread", "updated": iso(1)},
    }


def write_settings(extra: dict[str, Any] | None = None) -> None:
    config.SETTINGS_FILE.write_text(json.dumps({"agents": "claude", "plugins": {}, **(extra or {})}), encoding="utf-8")


class ReportBase(unittest.TestCase):
    def setUp(self) -> None:
        write_settings()
        morning_report.data_file().unlink(missing_ok=True)
        (config.DATA / "pr-recovery.sqlite3").unlink(missing_ok=True)
        with store.lock:
            store.state["threads"] = {tid: t for tid, t in store.state["threads"].items() if tid == "ORCH"}
            store.state["threads"].update(seed_threads())
        SqliteBoardStore.track_pr(config.DATA, "acme/shop", 2, "T2", "fix-2", "staging")
        SqliteBoardStore.track_pr(config.DATA, "acme/shop", 5, "T5", "old-5", "staging")
        with contextlib.closing(sqlite3.connect(config.DATA / "pr-recovery.sqlite3")) as db, db:
            db.execute("UPDATE prs SET attempts=2, ejected='abc', due=999999999999 WHERE pr=2")
            db.execute("UPDATE prs SET due=999999999999 WHERE pr=5")

    def report(self, **kw: Any) -> dict[str, Any]:
        return morning_report.generate(include_github=False, now=NOW, **kw)

    def ids(self, rep: dict[str, Any], cat: str) -> list[str]:
        return sorted(i["id"] for i in rep["items"] if i["category"] == cat)


class Classification(ReportBase):
    def test_every_bucket_gets_its_work(self) -> None:
        rep = self.report()
        self.assertEqual(self.ids(rep, "merged"), ["pr:acme/shop#1"])
        self.assertEqual(self.ids(rep, "retried_merged"), ["pr:acme/shop#2"])
        self.assertEqual(self.ids(rep, "not_merged"), ["pr:acme/shop#3", "pr:acme/shop#4"])
        self.assertEqual(self.ids(rep, "stale"), ["pr:acme/shop#5", "thread:T6"])
        self.assertEqual(rep["counts"], {"merged": 1, "retried_merged": 1, "not_merged": 2, "stale": 2, "decision_points": 4})
        by = {i["id"]: i for i in rep["items"]}
        self.assertIn("repair attempt", by["pr:acme/shop#2"]["reason"])
        self.assertIn("ejected", by["pr:acme/shop#2"]["reason"])
        self.assertEqual((by["pr:acme/shop#3"]["status"], by["pr:acme/shop#3"]["actions"]), ("green_ready", ["merge", "snooze"]))
        self.assertEqual(by["pr:acme/shop#4"]["status"], "ci_red")
        self.assertIn("retry", by["thread:T6"]["actions"])
        self.assertNotIn("pr:acme/shop#7", by, "merged outside the window")
        self.assertNotIn("thread:T8", by, "a fresh idle thread is not stale")
        self.assertIn("## Decision points: not merged (2)", rep["digest"])

    def test_live_github_rows_classify_conflicts_drafts_and_unknown_prs(self) -> None:
        gh = {"acme/shop": [
            {"number": 3, "state": "OPEN", "mergeable": "CONFLICTING", "updatedAt": iso(1), "title": "green and ready"},
            {"number": 9, "state": "OPEN", "isDraft": True, "updatedAt": iso(2), "title": "draft work", "headRefName": "d"},
            {"number": 10, "state": "MERGED", "mergedAt": iso(1), "updatedAt": iso(1), "title": "outside merge"},
        ]}
        items = morning_report.classify_items(morning_report._thread_snapshot(), gh, now=NOW)
        by = {i["id"]: i for i in items}
        self.assertEqual(by["pr:acme/shop#3"]["status"], "conflicts")
        self.assertEqual(by["pr:acme/shop#3"]["tags"], ["web", "launch"])
        self.assertEqual(by["pr:acme/shop#9"]["status"], "draft")
        self.assertEqual((by["pr:acme/shop#9"]["tags"], by["pr:acme/shop#9"]["group"]), ([], "shop"))
        self.assertEqual(by["pr:acme/shop#10"]["category"], "merged")

    def test_project_tags_attach_and_slice_the_report(self) -> None:
        rep = self.report()
        tag_counts = {t["tag"]: t["count"] for t in rep["tags"]}
        self.assertEqual(tag_counts, {"web": 3, "api": 2, "launch": 1, "ops": 1})
        web_view = morning_report.view(rep, tag="web")
        self.assertEqual(sorted(i["id"] for i in web_view["items"]), ["pr:acme/shop#1", "pr:acme/shop#3", "pr:acme/shop#5"])
        self.assertEqual(web_view["counts"]["decision_points"], 2)
        self.assertEqual(web_view["tags"], rep["tags"], "the pills keep every tag while sliced")
        self.assertEqual(morning_report.view(rep, tag="API")["counts"]["retried_merged"], 1)

    def test_github_is_skipped_quietly_when_gh_is_missing(self) -> None:
        old = os.environ.get("PATH", "")
        os.environ["PATH"] = str(TMP / "no-bin")
        try:
            rep = morning_report.generate(include_github=True, now=NOW, repos=["acme/shop"])
        finally:
            os.environ["PATH"] = old
        self.assertEqual(rep["sources"]["github"]["errors"], {"*": "gh is not installed"})
        self.assertEqual(rep["counts"]["merged"], 1)


class Schedule(ReportBase):
    def at(self, hour: int) -> float:
        lt = time.localtime(NOW)
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hour, 5, 0, 0, 0, -1))

    def test_once_a_day_after_the_configured_hour_and_persisted(self) -> None:
        write_settings({"plugins": {"morning-pr-report": {"hour": 9}}})
        self.assertEqual(morning_report.report_hour(), 9)
        early = morning_report.maybe_generate_scheduled(self.at(7))
        self.assertFalse(early["generated"])
        self.assertFalse(morning_report.data_file().exists())
        made = morning_report.maybe_generate_scheduled(self.at(10))
        self.assertTrue(made["generated"])
        saved = json.loads((config.DATA / "plugins" / "morning-pr-report" / "data.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["last_report_date"], time.strftime("%Y-%m-%d", time.localtime(self.at(10))))
        self.assertTrue(saved["latest"]["scheduled"])
        stamp = saved["latest"]["generatedAt"]
        again = morning_report.maybe_generate_scheduled(self.at(11))
        self.assertFalse(again["generated"])
        self.assertEqual(morning_report.load_data()["latest"]["generatedAt"], stamp)

    def test_top_level_hour_setting_and_default(self) -> None:
        self.assertEqual(morning_report.report_hour(), 8)
        write_settings({"morning_report_hour": 6})
        self.assertEqual(morning_report.report_hour(), 6)


class Actions(ReportBase):
    def setUp(self) -> None:
        super().setUp()
        self.report()

    def decisions(self) -> list[dict[str, Any]]:
        path = config.DATA / "decisions.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def test_snooze_sets_the_thread_and_drops_the_decision_point(self) -> None:
        res = morning_report.execute_action("pr:acme/shop#4", "snooze", params={"hours": 24})
        self.assertTrue(res["ok"])
        self.assertEqual((res["action"], res["item_id"]), ("snooze", "pr:acme/shop#4"))
        with store.lock:
            until = store.state["threads"]["T4"].get("snoozeUntil")
        self.assertTrue(until and store.ts(until) > time.time() + 23 * 3600)
        saved = morning_report.load_data()
        self.assertIn("pr:acme/shop#4", saved["snoozes"])
        self.assertEqual(saved["latest"]["counts"]["decision_points"], 3)
        fresh = morning_report.generate(include_github=False)
        item = next(i for i in fresh["items"] if i["id"] == "pr:acme/shop#4")
        self.assertTrue(item["snoozedUntil"])
        self.assertEqual(fresh["counts"]["decision_points"], 3, "the snooze survives a fresh report")
        self.assertTrue(any(d.get("decision") == "morning-report-action" and d.get("action") == "snooze" for d in self.decisions()))

    def test_snooze_dry_run_changes_nothing(self) -> None:
        res = morning_report.execute_action("thread:T6", "snooze", params={"dry_run": True})
        self.assertTrue(res["result"]["dryRun"])
        with store.lock:
            self.assertNotIn("snoozeUntil", store.state["threads"]["T6"])
        self.assertNotIn("thread:T6", morning_report.load_data().get("snoozes", {}))

    def test_merge_goes_through_the_owning_thread_or_plans_gh(self) -> None:
        res = morning_report.execute_action("pr:acme/shop#3", "merge", params={"dry_run": True})
        self.assertEqual((res["result"]["via"], res["result"]["thread"]), ("thread", "T3"))
        self.assertIn("MERGE REQUEST", res["result"]["message"])
        with store.lock:
            del store.state["threads"]["T3"]
        morning_report.generate(include_github=True, now=NOW, repos=[])
        rep = morning_report.load_data()["latest"]
        self.assertNotIn("pr:acme/shop#3", [i["id"] for i in rep["allItems"]])
        with self.assertRaises(ValueError):
            morning_report.execute_action("pr:acme/shop#4", "merge", params={"dry_run": True})
        with self.assertRaises(KeyError):
            morning_report.execute_action("pr:acme/shop#99", "merge")
        with self.assertRaises(ValueError):
            morning_report.execute_action("pr:acme/shop#4", "explode")

    def test_merge_without_thread_plans_the_gh_command(self) -> None:
        data = morning_report.load_data()
        for it in data["latest"]["allItems"]:
            if it["id"] == "pr:acme/shop#3":
                it["thread"] = ""
        morning_report.save_data(data)
        res = morning_report.execute_action("pr:acme/shop#3", "merge", params={"dry_run": True})
        self.assertEqual(res["result"]["via"], "gh")
        self.assertIn("gh pr merge 3 --repo acme/shop --auto --squash", res["result"]["command"])

    def test_retry_signals_pr_recovery_and_respects_a_users_hold(self) -> None:
        with store.lock:
            store.state["threads"]["T5"]["hold"] = {"by": "user", "why": "test hold"}
        dry = morning_report.execute_action("pr:acme/shop#5", "retry", params={"dry_run": True})
        self.assertTrue(dry["result"]["recoveryTrigger"])
        with contextlib.closing(sqlite3.connect(config.DATA / "pr-recovery.sqlite3")) as db, db:
            self.assertGreater(db.execute("SELECT due FROM prs WHERE pr=5").fetchone()[0], 0)
        res = morning_report.execute_action("pr:acme/shop#5", "retry")
        self.assertTrue(res["ok"])
        self.assertFalse(res["result"]["queued"], "a user's hold keeps the board's nudge out")
        with contextlib.closing(sqlite3.connect(config.DATA / "pr-recovery.sqlite3")) as db, db:
            self.assertEqual(db.execute("SELECT due FROM prs WHERE pr=5").fetchone()[0], 0, "recovery rechecks it now")
        self.assertTrue(morning_report.load_data()["actions"]["pr:acme/shop#5"]["done"])

    def test_close_plans_gh_for_a_pr_and_closes_a_stale_thread(self) -> None:
        pr = morning_report.execute_action("pr:acme/shop#5", "close", params={"dry_run": True})
        self.assertEqual(pr["result"]["command"], "gh pr close 5 --repo acme/shop")
        res = morning_report.execute_action("thread:T6", "close")
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["result"]["closed"])
        with store.lock:
            self.assertEqual(store.state["threads"]["T6"]["status"], "done")
        item = next(i for i in morning_report.load_data()["latest"]["allItems"] if i["id"] == "thread:T6")
        self.assertEqual(item["actionStatus"]["action"], "close")
        with self.assertRaises(ValueError):
            morning_report.execute_action("pr:acme/shop#1", "close")


class Plugin(ReportBase):
    def test_registered_builtin_with_card_and_actions(self) -> None:
        reg = plugins.PluginRegistry(data_root=config.DATA)
        self.assertIn("morning-pr-report", plugins.ensure_builtins_registered(reg))
        self.assertIn("morning-pr-report", plugins.BUILTIN_PLUGIN_IDS)
        m = reg.get("morning-pr-report").manifest
        self.assertEqual((m.name, m.version, m.default_enabled, m.tick_interval_s), ("Morning PR Report", "1.0.0", True, 300.0))
        self.assertEqual(m.capabilities, ("morning_report", "pr_management"))
        plugin = MorningReportPlugin()
        ctx = plugins.PluginContext("morning-pr-report", data_root=config.DATA)
        self.assertIn("first report", plugin.card(ctx)["headline"])
        rep = plugin.handle_action(ctx, "generate", {"include_github": False, "tag": "api"})
        self.assertEqual(rep["counts"]["retried_merged"], 1)
        self.assertEqual(plugin.handle_action(ctx, "latest", {})["counts"]["merged"], 1)
        card = plugin.card(ctx)
        self.assertEqual(card["metrics"]["stale"], 2)
        self.assertIn("1 merged", card["headline"])
        res = plugin.handle_action(ctx, "action", {"item_id": "thread:T6", "action": "snooze", "dry_run": True})
        self.assertTrue(res["ok"])
        with self.assertRaises(ValueError):
            plugin.handle_action(ctx, "action", {"item_id": "nope", "action": "snooze"})
        with self.assertRaises(ValueError):
            plugin.handle_action(ctx, "bogus", {})
        self.assertIn("generated", plugin.tick(ctx, time.time()))
        self.assertTrue(plugin.status(ctx)["ok"])


class Http(ReportBase):
    def setUp(self) -> None:
        super().setUp()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
        self.port = self.srv.server_port
        saved = web.HOSTS, web.ORIGINS
        web.HOSTS = {f"127.0.0.1:{self.port}"}
        web.ORIGINS = {f"http://127.0.0.1:{self.port}"}
        th = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        th.start()

        def stop() -> None:
            self.srv.shutdown()
            self.srv.server_close()
            th.join(timeout=3)
            web.HOSTS, web.ORIGINS = saved
        self.addCleanup(stop)

    def req(self, method: str, path: str, body: dict[str, Any] | None = None, *, authed: bool = True) -> tuple[int, dict[str, Any]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        headers = {"Host": f"127.0.0.1:{self.port}", "Origin": f"http://127.0.0.1:{self.port}"}
        if authed:
            headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        raw = json.dumps(body).encode() if body is not None else None
        if raw is not None:
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
        finally:
            conn.close()

    def test_routes_work_end_to_end_and_need_the_page(self) -> None:
        self.assertEqual(self.req("GET", "/api/morning-report", authed=False)[0], 401)
        self.assertEqual(self.req("POST", "/api/morning-report/generate", {}, authed=False)[0], 403)
        self.assertEqual(self.req("POST", "/api/morning-report/action", {"item_id": "x", "action": "snooze"}, authed=False)[0], 403)
        for route in ("/api/morning-report/generate", "/api/morning-report/action"):
            self.assertIn(route, web.RELAY_ACTIONS)
            self.assertNotIn(route, web.AGENT_PATHS)
            self.assertTrue(web.needs_user(route, {}))
            self.assertTrue(web.relay_may(route, {}))

        st, rep = self.req("GET", "/api/morning-report")
        self.assertEqual(st, 200, rep)
        self.assertEqual(rep["counts"]["not_merged"], 2)
        self.assertTrue(morning_report.data_file().is_file(), "the first read makes and keeps a report")
        st, sliced = self.req("GET", "/api/morning-report?tag=api")
        self.assertEqual((st, sliced["tag"]), (200, "api"))
        self.assertEqual(sorted(i["id"] for i in sliced["items"]), ["pr:acme/shop#2", "pr:acme/shop#4"])
        self.assertNotIn("allItems", sliced)
        self.assertEqual(self.req("GET", "/api/morning-report?window_hours=x")[0], 400)
        st, wide = self.req("GET", "/api/morning-report?refresh=1&window_hours=300")
        self.assertEqual(st, 200)
        self.assertEqual(wide["counts"]["merged"], 2, "a wider window reaches last week's merge")

        st, gen = self.req("POST", "/api/morning-report/generate", {"window_hours": 24, "include_github": False})
        self.assertEqual((st, gen["counts"]["merged"]), (200, 1))
        self.assertEqual(self.req("POST", "/api/morning-report/generate", {"repos": "acme/shop"})[0], 400)
        self.assertEqual(self.req("POST", "/api/morning-report/generate", {"include_github": "yes"})[0], 400)

        st, act = self.req("POST", "/api/morning-report/action", {"item_id": "thread:T6", "action": "snooze", "hours": 24})
        self.assertEqual(st, 200, act)
        self.assertEqual((act["ok"], act["action"], act["item_id"]), (True, "snooze", "thread:T6"))
        st, dry = self.req("POST", "/api/morning-report/action", {"item_id": "pr:acme/shop#3", "action": "merge", "dry_run": True})
        self.assertEqual((st, dry["result"]["dryRun"]), (200, True))
        self.assertEqual(self.req("POST", "/api/morning-report/action", {"item_id": "pr:acme/shop#3", "action": "nuke"})[0], 400)
        self.assertEqual(self.req("POST", "/api/morning-report/action", {"item_id": "pr:none#1", "action": "snooze"})[0], 404)
        self.assertEqual(self.req("POST", "/api/morning-report/action", {"action": "snooze"})[0], 400)
        st, after = self.req("GET", "/api/morning-report")
        item = next(i for i in after["items"] if i["id"] == "thread:T6")
        self.assertTrue(item["snoozedUntil"])
        self.assertEqual(after["counts"]["decision_points"], 3)


if __name__ == "__main__":
    unittest.main()

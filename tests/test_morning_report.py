"""The morning PR management report (board/morning_report.py) on an isolated data folder: classification into merged,
retried & merged, not merged and stale; project tags and the ?tag= slice; the once-a-day schedule kept in
<DATA>/plugins/morning-pr-report/data.json; the four quick actions (merge, retry, close, snooze) with dry runs; the
built-in plugin; the live HTTP routes with their auth; and the executive layers (KPI strip with its previous-period
change, 5 to 7 highlights, incidents, the per-board drill-down) over a real usage ledger and decision log."""
from __future__ import annotations

import contextlib
import gc
import http.client
import json
import os
import pathlib
import shutil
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


def stamp(hours_ago: float) -> float:
    return NOW - hours_ago * 3600


def write_ledger(rows: list[dict[str, Any]], decisions: list[dict[str, Any]]) -> None:
    """A real usage ledger and decision log in the isolated data folder (the files the fleet numbers are read from)."""
    (config.DATA / "usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    (config.DATA / "decisions.jsonl").write_text("".join(json.dumps(d) + "\n" for d in decisions), encoding="utf-8")


def run_row(run: str, tid: str, hours_ago: float, model: str, tokens: int, usd: float) -> dict[str, Any]:
    return {"ev": "start", "run": run, "thread": tid, "at": stamp(hours_ago), "engine": "claude", "model": model, "kind": "work",
            "end": stamp(hours_ago - 0.1), "tokens": tokens, "use": {model: {"in": tokens - 100, "out": 100, "cw": 0, "cr": 0, "usd": usd}}}


class Executive(ReportBase):
    def setUp(self) -> None:
        super().setUp()
        rows = [run_row("r1", "T1", 3, "opus", 2000, 2.0), run_row("r2", "T2", 5, "sonnet", 1000, 0.5),
                run_row("r3", "T3", 2, "opus", 3000, 3.0),
                run_row("p1", "T1", 30, "opus", 1000, 1.0)]            # the period before the window
        done = [{"at": iso(2), "thread": "T1", "decision": "complete", "source": "engine"},
                {"at": iso(4), "thread": "T2", "decision": "complete", "source": "engine"}]
        write_ledger(rows, done)

    def test_kpi_strip_has_the_seven_numbers_with_a_change_against_the_previous_period(self) -> None:
        ex = self.report()["executive"]
        kpis = {k["key"]: k for k in ex["kpis"]}
        self.assertEqual(list(kpis), ["boards", "launched", "completed", "decisionsPerThread", "threadsPerDay", "tokens", "costUsd"])
        self.assertEqual((kpis["boards"]["value"], kpis["launched"]["value"], kpis["completed"]["value"]), (1, 3, 2))
        self.assertEqual(kpis["tokens"]["value"], 6000 - 100 * 3 + 300)          # new input + output of the three runs
        self.assertEqual(kpis["costUsd"]["value"], 5.5)
        self.assertEqual(kpis["costUsd"]["display"], "$5.50")
        self.assertEqual((kpis["launched"]["prior"], kpis["launched"]["dir"], kpis["launched"]["verdict"]), (1, "up", "better"))
        self.assertEqual(kpis["costUsd"]["prior"], 1.0)
        self.assertEqual((kpis["costUsd"]["dir"], kpis["costUsd"]["verdict"]), ("up", "neutral"))
        self.assertIsNotNone(kpis["decisionsPerThread"]["value"])
        self.assertIsNotNone(kpis["threadsPerDay"]["value"])

    def test_boards_drill_down_threads_models_tokens_cost_and_open_items(self) -> None:
        ex = self.report()["executive"]
        self.assertEqual(len(ex["boards"]), 1)
        b = ex["boards"][0]
        self.assertTrue(b["local"])
        self.assertEqual((b["threads"], b["completed"], b["runs"], b["costUsd"]), (3, 2, 3, 5.5))
        self.assertEqual([(m["model"], m["runs"]) for m in b["models"]], [("opus", 2), ("sonnet", 1)])
        self.assertEqual(sorted(b["itemIds"]), ["pr:acme/shop#3", "pr:acme/shop#4", "pr:acme/shop#5", "thread:T6"])

    def test_highlights_are_five_to_seven_plain_bullets_with_their_prs(self) -> None:
        with store.lock:
            for n, (tag, title) in enumerate([("web", "feat(web): add the checkout page (#11)"), ("api", "feat: add a rate limiter"),
                                               ("ops", "fix(ops): restart the worker after a crash"), ("docs", "feat(docs): explain the setup"),
                                               ("mobile", "feat(mobile): offline mode"), ("search", "feat: faster search"),
                                               ("infra", "feat: autoscale the fleet"), ("ux", "feat: dark theme")], start=20):
                store.state["threads"][f"T{n}"] = {"id": f"T{n}", "goal": "g", "status": "done", "run": "idle", "driver": "board",
                                                   "cwd": str(TMP), "title": title, "tags": [tag], "updated": iso(1),
                                                   "pr": {"repo": "acme/shop", "number": n, "state": "MERGED", "mergedAt": iso(1),
                                                          "url": f"https://github.com/acme/shop/pull/{n}"}}
        hs = self.report()["executive"]["highlights"]
        self.assertTrue(5 <= len(hs) <= 7, [h["text"] for h in hs])
        text = " ".join(h["text"] for h in hs)
        self.assertNotIn("feat(", text)
        self.assertNotIn("(#11)", text)
        self.assertIn("Add the checkout page", text)
        self.assertEqual(hs[-1]["area"], "Also shipped", "more than seven areas fold into a last bullet")
        self.assertTrue(all(h["refs"] and h["refs"][0]["ref"].startswith("acme/shop#") for h in hs))

    def test_few_changes_make_few_bullets_and_a_big_group_splits_up_to_five(self) -> None:
        hs = self.report()["executive"]["highlights"]          # T1 (web) and T2 (api) merged in the window
        self.assertEqual(len(hs), 2, "nothing is made up to reach five")
        with store.lock:
            for n in range(30, 36):
                store.state["threads"][f"T{n}"] = {"id": f"T{n}", "goal": "g", "status": "done", "run": "idle", "driver": "board",
                                                   "cwd": str(TMP), "title": f"feat: change number {n}", "tags": ["web"], "updated": iso(1),
                                                   "pr": {"repo": "acme/shop", "number": n, "state": "MERGED", "mergedAt": iso(1)}}
        hs = self.report()["executive"]["highlights"]
        self.assertEqual(len(hs), 5, [h["text"] for h in hs])
        self.assertEqual(sum(h["count"] for h in hs), 8)

    def test_incidents_list_failing_checks_and_stale_blockers_or_say_none(self) -> None:
        inc = self.report()["executive"]["incidents"]
        kinds = {i["item"]: i["kind"] for i in inc}
        self.assertEqual(kinds["pr:acme/shop#4"], "ci")
        self.assertEqual(kinds["pr:acme/shop#5"], "ci")
        self.assertNotIn("pr:acme/shop#3", kinds, "a green PR is not an incident")
        with store.lock:
            for tid in ("T4", "T5", "T6"):
                store.state["threads"][tid]["status"] = "done"
                store.state["threads"][tid].pop("pr", None)
        SqliteBoardStore.track_pr(config.DATA, "acme/shop", 2, "T2", "fix-2", "staging")
        clean = self.report()["executive"]
        self.assertEqual([i for i in clean["incidents"] if i["kind"] == "ci"], [])
        self.assertIn("Executive summary", self.report()["digest"])

    def test_escalated_pr_is_an_incident_and_an_unreadable_ledger_is_said_not_zeroed(self) -> None:
        with contextlib.closing(sqlite3.connect(config.DATA / "pr-recovery.sqlite3")) as db, db:
            db.execute("UPDATE prs SET escalated='1' WHERE pr=5")
        ex = self.report()["executive"]
        self.assertEqual(next(i for i in ex["incidents"] if i["item"] == "pr:acme/shop#5")["kind"], "escalation")

        class Broken:
            board_id = "local"

            def collect(self, lo: float, hi: float) -> dict[str, Any]:
                raise RuntimeError("no ledger")
        down = morning_report.generate(include_github=False, now=NOW, collectors=[Broken()])["executive"]
        self.assertEqual(down["boards"][0]["unreachable"], True)
        self.assertTrue(any(i["kind"] == "board" for i in down["incidents"]))
        self.assertEqual(down["kpis"][0]["value"], 0, "no board answered")

    def test_peer_boards_appear_as_rows_without_open_items(self) -> None:
        from board import metrics_feedback

        class Peer:
            board_id = "peer-one"

            def collect(self, lo: float, hi: float) -> dict[str, Any]:
                counts = {"work_threads": 4, "completed_threads": 3, "work_tokens": 5000, "spend_usd": 2.0, "runs": 6,
                          "work_decisions": 2, "models": {"haiku": {"runs": 6, "tokens": 5000, "spend_usd": 2.0, "threads": 4}}}
                return {"board_id": "peer-one", "counts": counts}
        cols = [metrics_feedback.LocalMetricsCollector(config.DATA, "main-board"), Peer()]
        ex = morning_report.generate(include_github=False, now=NOW, collectors=cols)["executive"]
        by = {b["id"]: b for b in ex["boards"]}
        self.assertEqual(ex["kpis"][0]["value"], 2)
        self.assertTrue(by["main-board"]["local"] and by["main-board"]["itemIds"])
        self.assertEqual((by["peer-one"]["threads"], by["peer-one"]["costUsd"], by["peer-one"]["itemIds"]), (4, 2.0, []))
        self.assertEqual(by["peer-one"]["models"][0]["model"], "haiku")
        kpis = {k["key"]: k for k in ex["kpis"]}
        self.assertEqual((kpis["launched"]["value"], kpis["costUsd"]["value"]), (7, 7.5))

    def test_view_and_routes_carry_the_executive_layer(self) -> None:
        rep = self.report()
        sliced = morning_report.view(rep, tag="web")
        self.assertEqual(sliced["executive"], rep["executive"], "the fleet layer does not change with a tag slice")
        self.assertIn("Bugs and incidents", sliced["digest"])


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


def tearDownModule() -> None:
    gc.collect()                    # an open SQLite handle would keep the folder locked on Windows
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

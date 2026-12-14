"""T463: the Settings page (first in the settings menu): how the board runs, from board-settings.json. Each setting
shows its value, what it does and its default; a change from the page is written to the file (every other key kept)
and applies without a restart, because the board reads the file fresh. Policies stay on "who decides".
Run:  python -I -m pytest tests/test_run_settings.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-run-settings-test-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import agents, config, continuity, decider, rounds, runsettings, selfupdate, store, web
assert config.DATA == TMP / "data", "tests must never touch the real data folder"
PAGE = (HERE / "static" / "board.js").read_text(encoding="utf-8")
HTML = (HERE / "static" / "index.html").read_text(encoding="utf-8")


class FakeRequest(web.H):
    def __init__(self, path, body=None, cookie=True, agent=""):
        raw = json.dumps(body or {}).encode()
        self.path, self.rfile = path, io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Origin": f"http://127.0.0.1:{config.PORT}",
                        "Host": f"127.0.0.1:{config.PORT}"}
        if cookie:
            self.headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
        self._who = agent
        self.out = None

    def _agent(self):
        return self._who

    def _agent_refused(self, who, what):
        pass

    def _refuse(self, code, why):
        self.out = (code, {"error": why})

    def _json(self, code, obj):
        self.out = (code, obj)


class Base(unittest.TestCase):
    def setUp(self):
        d = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        self.file = d / "board-settings.json"
        self.addCleanup(setattr, config, "SETTINGS_FILE", config.SETTINGS_FILE)
        config.SETTINGS_FILE = self.file
        store.state.clear()
        store.state.update({"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done"}},
                            "messages": [], "permissions": []})
        self.addCleanup(setattr, store, "save_and_push", store.save_and_push)
        store.save_and_push = lambda: None

    def write(self, obj):
        self.file.write_text(json.dumps(obj), encoding="utf-8")

    def saved(self):
        return json.loads(self.file.read_text(encoding="utf-8"))

    def item(self, key):
        return next(i for g in runsettings.describe()["groups"] for i in g["items"] if i["key"] == key)


class Describe(Base):
    def test_everything_the_task_names_is_there(self):
        self.write({"continuity": {"order": {"work": ["claude", "codex", "pi"]}, "wait_minutes": 30}})
        keys = {i["key"] for g in runsettings.describe()["groups"] for i in g["items"]}
        for k in ["continuity.order." + x for x in ("work", "orch", "decider", "review", "probe")] + [
                "continuity.enabled", "continuity.wait_minutes", "continuity.return",
                "continuity.cost_caps_usd.pi.per_thread", "continuity.cost_caps_usd.pi.per_day",
                "claude_routing", "models.small", "models.medium", "models.large", "models.hierarchical",
                "models.orch", "models.decider", "review_tiers.claude.deep.model", "models.summary",
                "effort.work", "effort.orch", "effort.decider", "review_tiers.claude.deep.effort", "effort.summary",
                "reader.mode", "reader.timeout_s", "state:rounds.on", "state:rounds.every_min", "rounds_relist_minutes", "default_where",
                "self_update.check_min", "self_update.settle_min", "self_update.gap_min", "self_update.quiet_min"]:
            self.assertIn(k, keys)
        self.assertEqual(self.item("continuity.order.work")["value"], ["claude", "codex", "pi"])
        self.assertEqual((self.item("continuity.wait_minutes")["value"], self.item("continuity.wait_minutes")["set"]), (30, True))
        # not in the file: its default, said as such
        it = self.item("models.large")
        self.assertEqual((it["value"], it["set"], it["default"]), (agents.OPUS_PLANS, False, agents.OPUS_PLANS))
        self.assertEqual(self.item("state:rounds.every_min")["value"], 15)
        for g in runsettings.describe()["groups"]:
            for i in g["items"]:
                self.assertTrue(i["about"] and i["title"] and i["applies"], i["key"])

    def test_no_policy_here(self):
        # who may decide what, the limits and the repository rules stay on "who decides"
        keys = " ".join(i["key"] for g in runsettings.describe()["groups"] for i in g["items"])
        for word in ("classes", "limits", "repo_rules", "preset", "spend_per", "decisions_per_hour"):
            self.assertNotIn(word, keys)


class Save(Base):
    def test_one_value_changes_the_rest_stays(self):
        self.write({"_about": "mine", "github_owner": "acme", "continuity": {"enabled": True, "order": {"work": ["claude"]}}})
        self.assertEqual(runsettings.save("continuity.order.work", ["codex", "claude", "codex"]), "")
        got = self.saved()
        self.assertEqual(got["continuity"]["order"]["work"], ["codex", "claude"])     # each engine once
        self.assertEqual((got["_about"], got["github_owner"], got["continuity"]["enabled"]), ("mine", "acme", True))
        self.assertEqual(continuity.order("work"), ["codex", "claude"])               # in force at once

    def test_without_a_file_it_starts_from_the_example(self):
        self.assertFalse(self.file.exists())
        self.assertEqual(runsettings.save("default_where", "local"), "")
        got = self.saved()
        example = json.loads((HERE / "board-settings.example.json").read_text(encoding="utf-8"))
        self.assertEqual(got["default_where"], "local")
        self.assertEqual(got["continuity"], example["continuity"])
        self.assertEqual(got["events"], example["events"])

    def test_an_unreadable_file_is_never_written_over(self):
        self.file.write_text("{ not json", encoding="utf-8")
        self.assertIn("can't be read", runsettings.save("default_where", "local"))
        self.assertEqual(self.file.read_text(encoding="utf-8"), "{ not json")

    def test_wrong_values_are_refused(self):
        self.write({})
        for key, v in (("continuity.wait_minutes", -1), ("continuity.wait_minutes", 1.5), ("continuity.return", "maybe"),
                       ("continuity.order.work", ["claude", "gpt"]), ("continuity.enabled", "yes"),
                       ("models.small", "gpt-5"), ("models.small", "opus; rm -rf"), ("effort.work", "huge"),
                       ("state:rounds.every_min", 2), ("nope", 1)):
            self.assertNotEqual(runsettings.save(key, v), "", (key, v))
        self.assertEqual(self.saved(), {})

    def test_reset_goes_back_to_the_default(self):
        self.write({"models": {"small": "claude-opus-5-5"}})
        self.assertEqual(self.item("models.small")["value"], "claude-opus-5-5")
        self.assertEqual(runsettings.save("models.small", reset=True), "")
        self.assertEqual(self.saved(), {"models": {}})
        self.assertEqual(self.item("models.small")["value"], agents.CLAUDE_SONNET)

    def test_the_review_round_is_kept_in_the_state(self):
        self.write({})
        self.assertEqual(runsettings.save("state:rounds.on", False), "")
        self.assertEqual(runsettings.save("state:rounds.every_min", 30), "")
        self.assertEqual((store.state["orchRounds"]["on"], store.state["orchRounds"]["every_min"]), (False, 30))
        self.assertEqual(self.saved(), {})
        self.assertEqual(self.item("state:rounds.on")["value"], False)


class AppliesWithoutRestart(Base):
    def test_models_by_size_and_the_orchestrators(self):
        self.write({"models": {"small": "haiku", "large": "claude-opus-5-5", "orch": "sonnet"}})
        self.assertEqual(agents.claude_route("T1", {"size": "small"}), "claude-haiku-5-5")
        self.assertEqual(agents.claude_route("T1", {"size": "large"}), "claude-opus-5-5")
        self.assertEqual(agents.claude_route("T1", {"size": "medium"}), agents.CLAUDE_SONNET)       # untouched
        self.assertEqual(agents.claude_route("ORCH", {}), agents.CLAUDE_SONNET)
        self.assertEqual(agents.claude_route("T1", {"size": "small", "model": "opus"}), agents.CLAUDE_OPUS)   # the thread's own wins
        self.write({})
        self.assertEqual(agents.claude_route("T1", {"size": "large"}), agents.OPUS_PLANS)
        self.assertEqual(agents.claude_route("ORCH", {}), agents.CLAUDE_OPUS)

    def test_effort_per_kind(self):
        self.write({"effort": {"work": "medium", "orch": "max", "decider": "high", "summary": "medium"}})
        self.assertEqual(agents.default_effort("T1", {}), "medium")
        self.assertEqual(agents.default_effort("ORCH", {}), "max")
        self.assertEqual(decider.effort(), "high")
        self.assertEqual((agents.codex_effort("max"), decider.pi_thinking("max")), ("xhigh", "xhigh"))
        self.write({})
        self.assertEqual((agents.default_effort("T1", {}), decider.effort(), decider.model_claude()),
                         ("high", "low", "claude-sonnet-5-5"))

    def test_the_text_reader(self):
        from board import reader
        self.write({})
        self.assertEqual(runsettings.save("reader.mode", "shadow"), "")
        self.assertEqual(reader.mode(), "shadow")

    def test_relist_after_the_users_minutes(self):
        now = time.time()
        entry = {"sig": "a", "at": now - 3601}
        self.write({})
        self.assertFalse(rounds.relist(entry, "a", now))                # the default: listed once
        self.assertTrue(rounds.relist(entry, "b", now))                 # changed: listed again
        self.write({"rounds_relist_minutes": 60})
        self.assertTrue(rounds.relist(entry, "a", now))
        self.assertFalse(rounds.relist({"sig": "a", "at": now - 60}, "a", now))

    def test_self_update_timings(self):
        self.write({"self_update": {"gap_min": 10, "quiet_min": 1}})
        for name in ("MIN_GAP", "QUIET"):
            os.environ.pop(selfupdate.TIMINGS[name][1], None)
        self.assertEqual((selfupdate.timing("MIN_GAP"), selfupdate.timing("QUIET")), (600.0, 60.0))
        self.assertEqual(selfupdate.timing("SETTLE"), float(selfupdate.SETTLE))
        os.environ["BOARD_UPDATE_GAP_S"] = "5"
        self.addCleanup(os.environ.pop, "BOARD_UPDATE_GAP_S", None)
        self.assertEqual(selfupdate.timing("MIN_GAP"), float(selfupdate.MIN_GAP))   # the environment wins
        self.assertIn("BOARD_UPDATE_GAP_S", self.item("self_update.gap_min").get("locked", ""))
        self.assertIn("BOARD_UPDATE_GAP_S", runsettings.save("self_update.gap_min", 20))


class ReviewT497(Base):
    """The independent review of T463 (T497): effort for work and the orchestrator really applies, the Codex and Pi
    review tiers, the settings the page left out."""
    def test_threads_are_made_without_an_effort_so_the_setting_applies(self):
        from board import threads
        store.state["threads"].clear()
        self.assertTrue(threads.ensure_orch())
        self.assertNotIn("effort", store.state["threads"]["ORCH"])
        src = (HERE / "board" / "threads.py").read_text(encoding="utf-8")
        self.assertNotIn('"effort": "high"', src)
        self.write({"effort": {"work": "max", "orch": "low"}})
        self.assertEqual(agents.effort_of("ORCH", store.state["threads"]["ORCH"]), "low")
        self.assertEqual(agents.effort_of("T1", {"id": "T1"}), "max")
        self.assertEqual(agents.effort_of("T1", {"id": "T1", "effort": "medium"}), "medium")   # its own wins
        t = {"id": "T1", "cwd": str(TMP), "engine": "codex"}
        args = agents.codex_exec_args(t, "", "go")
        self.assertIn("model_reasoning_effort=xhigh", args)                                   # max, as Codex says it

    def test_the_stored_creation_default_is_dropped_at_load(self):
        src = (HERE / "board" / "store.py").read_text(encoding="utf-8")
        self.assertIn('if _t.get("effort") == "high" and _t.get("kind") != "review":', src)

    def test_effort_migration_runs_once_and_preserves_later_explicit_choices(self):
        saved = {"threads": {"T1": {"effort": "high"}, "T2": {"kind": "review", "effort": "high"},
                             "T3": {"effort": "medium"}}}
        store.migrate_effort_defaults(saved)
        self.assertNotIn("effort", saved["threads"]["T1"])
        self.assertEqual(saved["threads"]["T2"]["effort"], "high")
        self.assertEqual(saved["threads"]["T3"]["effort"], "medium")
        saved["threads"]["T1"]["effort"] = "high"
        saved["threads"]["T4"] = {"effort": "high"}
        store.migrate_effort_defaults(saved)
        self.assertEqual(saved["threads"]["T1"]["effort"], "high")
        self.assertEqual(saved["threads"]["T4"]["effort"], "high")

    def test_codex_and_pi_review_tiers(self):
        from board import reviewgate
        self.write({})
        self.assertEqual(runsettings.save("review_tiers.codex.deep.effort", "max"), "")
        self.assertEqual(runsettings.save("review_tiers.pi.deep.model", "openrouter/x/y"), "")
        self.assertEqual(reviewgate.tier("codex")["effort"], "max")
        self.assertEqual(reviewgate.tier("pi")["model"], "openrouter/x/y")
        self.assertEqual(agents.codex_effort(reviewgate.tier("codex")["effort"]), "xhigh")

    def test_the_settings_the_page_left_out(self):
        self.write({})
        for key, v in (("ledger", "C:/x/ledger.md"), ("github_owner", "acme"), ("protected_setup", "the Ubuntu setup"),
                       ("default_folder", "/work")):
            self.assertEqual(runsettings.save(key, v), "")
            self.assertEqual(config.setting(key), v)
        self.assertEqual(runsettings.save("codex_dirs", "/a; /b ;"), "")
        self.assertEqual(config.setting("codex_dirs"), ["/a", "/b"])
        self.assertEqual(runsettings.save("github_owner", reset=True), "")
        self.assertIsNone(config.setting("github_owner"))

    def test_an_events_level_never_drops_the_others(self):
        from board import events
        self.write({})
        self.assertEqual(runsettings.save("events.levels.soon.delay_s", 120), "")
        lv = events.event_settings()["levels"]
        self.assertEqual((lv["now"]["delay_s"], lv["soon"]["delay_s"], lv["digest"]["delay_s"]), (0, 120, 3600))
        self.assertEqual(runsettings.save("events.levels.soon.delay_s", reset=True), "")
        self.assertEqual(events.event_settings()["levels"]["soon"]["delay_s"], 600)
        self.assertEqual(set(events.event_settings()["levels"]), {"now", "soon", "digest"})

    def test_model_rows_say_when_they_apply(self):
        self.write({})
        self.assertEqual(self.item("codex_model")["applies"], "from the next run")   # main picks the Codex model at each run (config.codex_pick)
        self.assertIn("keeps it", self.item("pi_model")["about"])


class Api(Base):
    def test_the_page_reads_and_changes_them(self):
        self.write({})
        r = FakeRequest("/api/run-settings")
        r.do_GET()
        self.assertEqual(r.out[0], 200)
        self.assertTrue(r.out[1]["groups"])
        r = FakeRequest("/api/run-settings", {"key": "continuity.wait_minutes", "value": 20})
        r.do_POST()
        self.assertEqual(r.out[0], 200)
        self.assertEqual(self.saved()["continuity"]["wait_minutes"], 20)
        r = FakeRequest("/api/run-settings", {"key": "continuity.wait_minutes", "value": "x"})
        r.do_POST()
        self.assertEqual(r.out[0], 400)

    def test_agents_cannot_change_them(self):
        self.write({})
        self.assertTrue(web.needs_user("/api/run-settings", {}))
        r = FakeRequest("/api/run-settings", {"key": "default_where", "value": "local"}, cookie=False, agent="T7")
        r.do_POST()
        self.assertEqual(r.out[0], 403)
        self.assertEqual(self.saved(), {})


class Page(unittest.TestCase):
    def test_settings_first_in_the_menu_and_its_dialog(self):
        self.assertLess(HTML.index('data-menu="settings"'), HTML.index('data-menu="who"'))
        self.assertNotIn('data-menu="rounds"', HTML)                     # moved into the Settings page
        for part in ('<dialog class="who marked rs" id="rs"', 'id="rs-body"', 'id="rs-foot" role="status"'):
            self.assertIn(part, HTML)
        self.assertIn('if(it.dataset.menu==="settings"){', PAGE)
        self.assertIn('fetch("/api/run-settings"', PAGE)
        self.assertIn('post("/api/run-settings",{key,...change})', PAGE)


if __name__ == "__main__":
    unittest.main()

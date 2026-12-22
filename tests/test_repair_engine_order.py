"""The engine a repair thread starts on comes from the configured order only."""
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

TMP = tempfile.TemporaryDirectory()
os.environ["BOARD_DATA"] = TMP.name
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, config, continuity, pr_sweep


MINE = pathlib.Path(TMP.name) / "settings.json"        # never the checkout's own board-settings.json


def settings(**kw):
    MINE.write_text(json.dumps(kw))


class RepairEngineOrder(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(config, "SETTINGS_FILE", MINE)
        patcher.start()
        self.addCleanup(patcher.stop)
        MINE.write_text("{}")

    def tearDown(self):
        MINE.write_text("{}")

    def test_engines_left_out_of_the_order_are_not_candidates(self):
        settings(agents="claude", continuity={"enabled": True, "order": {"work": ["claude"], "orch": ["claude"]}})
        with patch.object(agents, "engine_missing", return_value=""), patch.object(continuity, "is_out", return_value=False):
            self.assertEqual(pr_sweep._repair_engine(), ("claude", "claude"))
            # the only configured engine is excluded: nothing is left, and Codex or Antigravity do not take its place
            self.assertEqual(pr_sweep._repair_engine(exclude={"claude"}), ("", ""))

    def test_next_configured_engine_when_the_first_is_out(self):
        settings(agents="claude", continuity={"enabled": True, "order": {"work": ["claude", "antigravity"], "orch": ["claude"]}})
        with patch.object(agents, "engine_missing", return_value=""), \
                patch.object(continuity, "is_out", side_effect=lambda e: e == "claude"):
            self.assertEqual(pr_sweep._repair_engine(), ("antigravity", "antigravity"))

    def test_without_continuity_only_the_primary_engine(self):
        settings(agents="claude")
        with patch.object(agents, "engine_missing", return_value=""):
            self.assertEqual(pr_sweep._repair_engine(), ("claude", "claude"))
            self.assertEqual(pr_sweep._repair_engine(exclude={"claude"}), ("", ""))


# ---- the orchestrator's engine: each case runs in a board process of its own (its own data folder and settings), so
# nothing of it reaches the other tests' boards ----
import subprocess

HERE = pathlib.Path(__file__).resolve().parent.parent

SCRIPT = r'''
import json, pathlib, sys
sys.path.insert(0, sys.argv[1])
from unittest.mock import patch
from board import agents, config, continuity, runs, store, threads

def settings(**kw):
    config.SETTINGS_FILE.write_text(json.dumps(kw))

def fresh():
    store.state.clear()
    store.state.update({"threads": {"ORCH": {"id": "ORCH", "engine": "codex", "model": "", "run": "idle", "status": "need"}},
                        "messages": [], "permissions": []})
    store.procs.clear()
    return {"id": "m1", "thread": "ORCH", "text": "go", "state": "queued"}

def engine():
    return store.state["threads"]["ORCH"]["engine"]

out = {}
with patch.object(agents, "engine_missing", return_value=""), patch.object(agents, "pick_engine", lambda e, m=None: (e, "", "")):
    msg = fresh(); settings(agents="claude", continuity={"enabled": True, "order": {"work": ["claude", "antigravity"]}})
    runs.engine_known_out("ORCH", msg); out["left_out"] = engine()
    msg = fresh(); settings(continuity={"enabled": True, "order": {"orch": ["claude", "antigravity"]}})
    with store.lock:
        continuity.mark_out({"engine": "claude", "kind": "limit", "until": "2999-01-01T00:00:00Z"})
    runs.engine_known_out("ORCH", msg); out["skips_out"] = engine()
    store.state["accounts"] = {}
    msg = fresh(); settings(agents="codex")
    with store.lock:
        out["hand_change"] = threads.change_engine("ORCH", "antigravity", "")
    runs.engine_known_out("ORCH", msg); out["hand_holds"] = engine()
    settings(agents="claude")
    runs.engine_known_out("ORCH", msg); out["settings_changed"] = engine()
    msg = fresh(); settings()
    runs.engine_known_out("ORCH", msg); out["no_settings"] = engine()
    fresh()
    with store.lock:
        out["accepts"] = [threads.change_engine("ORCH", "claude", ""), engine(), threads.change_engine("ORCH", "pi", ""),
                          threads.change_engine("NOPE", "claude", "")]
print("RESULT " + json.dumps(out))
'''


def orch_results():
    with tempfile.TemporaryDirectory() as tmp:
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
        env.update(BOARD_DATA=tmp, BOARD_SETTINGS=str(pathlib.Path(tmp) / "board-settings.json"))
        p = subprocess.run([sys.executable, "-I", "-c", SCRIPT, str(HERE)], env=env, capture_output=True, text=True,
                           timeout=120, check=True)
    return json.loads(next(x for x in p.stdout.splitlines() if x.startswith("RESULT "))[7:])


def test_an_engine_the_settings_left_out_is_not_started():
    assert orch_results()["left_out"] == "claude"


def test_it_skips_a_listed_engine_that_is_out():
    assert orch_results()["skips_out"] == "antigravity"


def test_a_choice_made_by_hand_holds_until_the_settings_change():
    r = orch_results()
    assert (r["hand_change"], r["hand_holds"], r["settings_changed"]) == ("", "antigravity", "claude")


def test_nothing_is_changed_when_the_settings_name_no_engine():
    assert orch_results()["no_settings"] == "codex"


def test_the_engine_change_accepts_the_orchestrator_and_says_why_not():
    ok, engine, pi, nope = orch_results()["accepts"]
    assert (ok, engine, nope) == ("", "claude", "unknown thread")
    assert "orchestrator runs on" in pi

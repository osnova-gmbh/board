"""Codex: the desktop app's codex.exe is found by its newest folder, and the Codex model follows the work's size
(config.codex_pick): Opus-style work on codex_model_large at codex_effort_large, the rest on codex_model_small, a
thread's own model first, codex_model when the mapped one is missing from the account's list or refused.
Run:  python -I tests\\test_codex_by_size.py
"""
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-codex-size-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config, continuity

LUNA, ASTRA, SOL = "gpt-6-luna", "gpt-6.3-astra", "gpt-6.1-sol"


def settings(**kw):
    return mock.patch.object(config, "setting", lambda name, default=None: kw.get(name, default))


def catalog(*slugs):
    return mock.patch.object(config, "codex_catalog", lambda: list(slugs))


class Binary(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="windowsapps-"))
        for v in ("26.1208.1.0", "26.1209.2433.0", "26.1209.900.0"):
            exe = self.root / f"OpenAI.Codex_{v}_x64__abc" / "app" / "resources" / "codex.exe"
            exe.parent.mkdir(parents=True)
            exe.write_text("", encoding="utf-8")
        (self.root / "OpenAI.Codex_26.9999.0.0_x64__abc").mkdir()          # no codex.exe in it: skipped
        self.addCleanup(setattr, agents, "_CODEX", None)
        agents._CODEX = None

    def test_the_newest_app_folder_wins_by_version_number(self):
        with mock.patch.object(agents, "WINDOWSAPPS", self.root):
            self.assertIn("OpenAI.Codex_26.1209.2433.0_", agents.find_codex())

    def test_when_the_folder_cannot_be_listed_windows_is_asked(self):
        app = self.root / "OpenAI.Codex_26.1208.1.0_x64__abc"
        out = mock.Mock(stdout=str(app) + "\n")
        with mock.patch.object(agents, "WINDOWSAPPS", self.root / "denied"), \
                mock.patch.object(agents.subprocess, "run", return_value=out):
            self.assertEqual(agents.find_codex(), str(app / "app" / "resources" / "codex.exe"))

    def test_without_the_app_it_is_the_codex_on_path(self):
        with mock.patch.object(agents, "WINDOWSAPPS", self.root / "denied"), \
                mock.patch.object(agents.subprocess, "run", side_effect=OSError), \
                mock.patch.object(agents.shutil, "which", return_value="C:/x/codex.exe"):
            self.assertEqual(agents.find_codex(), "C:/x/codex.exe")


class ByWork(unittest.TestCase):
    def test_the_orchestrator_and_large_work_take_the_large_model_at_medium_effort(self):
        with settings(), catalog(LUNA, ASTRA, SOL):
            for t in ({"id": "ORCH"}, {"id": "T1", "size": "large"}, {"id": "T2", "size": "hierarchical"},
                      {"id": "T3", "kind": "review"}, {"id": "T4"}):
                self.assertEqual(config.codex_pick(t), (ASTRA, "medium"), t)

    def test_small_and_medium_work_take_the_small_model(self):
        with settings(), catalog(LUNA, ASTRA, SOL):
            for size in ("small", "medium"):
                self.assertEqual(config.codex_pick({"id": "T1", "size": size}), (SOL, ""))
            self.assertEqual(config.codex_model(), SOL)

    def test_settings_change_the_models_and_the_effort(self):
        with settings(codex_model_large="m-big", codex_effort_large="high", codex_model_small="m-small"), catalog():
            self.assertEqual(config.codex_pick({"id": "ORCH"}), ("m-big", "high"))
            self.assertEqual(config.codex_pick({"id": "T1", "size": "small"}), ("m-small", ""))

    def test_a_threads_own_model_wins(self):
        with settings(), catalog(LUNA, ASTRA, SOL):
            t = {"id": "ORCH", "engine": "codex", "model": "gpt-own"}
            self.assertEqual(config.codex_pick(t), ("gpt-own", ""))

    def test_a_model_missing_from_the_accounts_list_gives_way_to_luna(self):
        with settings(), catalog(LUNA):
            self.assertEqual(config.codex_pick({"id": "ORCH"}), (LUNA, ""))
            self.assertEqual(config.codex_pick({"id": "T1", "size": "small"}), (LUNA, ""))
        with settings(codex_model="gpt-last"), catalog("gpt-last"):
            self.assertEqual(config.codex_model({"id": "ORCH"}), "gpt-last")

    def test_the_effort_of_a_run_follows_the_mapped_model_only(self):
        with settings(), catalog(LUNA, ASTRA, SOL):
            orch = {"id": "ORCH", "effort": "high", "cwd": str(TMP)}
            self.assertEqual(agents.thread_codex_effort(orch, ASTRA), "medium")
            self.assertEqual(agents.thread_codex_effort(orch, "gpt-own"), "high")
            args = agents.codex_exec_args(orch, config.codex_model(orch), "hi", [])
            self.assertIn("model_reasoning_effort=medium", args)
        with settings(), catalog(LUNA):
            args = agents.codex_exec_args(orch, config.codex_model(orch), "hi", [])
            self.assertIn("model_reasoning_effort=high", args)

    def test_a_model_a_run_found_refused_gives_way_to_luna_and_codex_stays_in(self):
        self.addCleanup(config._refused.clear)
        t = {"id": "T1", "engine": "codex", "size": "large", "model": ""}
        msg = {"id": "m1", "state": "failed", "answer": "x", "account": True}
        with settings(), catalog():
            self.assertEqual(config.codex_model(t), ASTRA)
            moved = continuity.failover("T1", t, msg, {"engine": "codex", "kind": "model", "when": "", "until": ""})
            self.assertTrue(moved)
            self.assertEqual((msg["state"], config.codex_model(t)), ("queued", LUNA))
            self.assertFalse(continuity.is_out("codex"))


if __name__ == "__main__":
    unittest.main()

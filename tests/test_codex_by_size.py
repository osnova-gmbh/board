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


class Newest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, agents, "_CODEX", None)
        agents._CODEX = None
        agents._VERSIONS.clear()
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="codex-cands-"))
        self.exes = {}
        for n in ("app", "npm", "path"):
            f = self.root / n / "codex.exe"
            f.parent.mkdir()
            f.write_text("", encoding="utf-8")
            self.exes[n] = str(f)

    def pick(self, versions, order=("app", "npm", "path")):
        by = {self.exes[n]: versions[n] for n in order}

        def run(args, **kw):
            v = by[args[0]]
            if v is None:
                raise OSError("no")
            return mock.Mock(stdout=f"codex-cli {v}\n")
        with mock.patch.object(agents, "codex_candidates", lambda: [self.exes[n] for n in order]), \
                mock.patch.object(agents.subprocess, "run", run):
            return agents.find_codex()

    def test_the_highest_version_wins(self):
        self.assertEqual(self.pick({"app": "0.177.0-alpha.2.1", "npm": "0.177.4", "path": "0.163.0"}), self.exes["npm"])

    def test_windows_helpers_must_be_present_and_have_launchable_paths(self):
        vendor = self.root / "npm"
        while len(str(vendor / "codex-resources" / "codex-windows-sandbox-setup.exe")) < 260:
            vendor /= "long-install"
        native = vendor / "bin" / "codex.exe"
        native.parent.mkdir(parents=True)
        native.write_text("", encoding="utf-8")
        self.exes["npm"] = str(native)
        for exe in self.exes.values():
            resources = pathlib.Path(exe).parent.parent / "codex-resources"
            resources.mkdir(exist_ok=True)
            for name in ("codex-windows-sandbox-setup.exe", "codex-command-runner.exe"):
                (resources / name).write_text("", encoding="utf-8")
        self.assertEqual(self.pick({"app": "0.169.1", "npm": "0.178.0", "path": "0.177.4"}), self.exes["path"])

    def test_an_incomplete_windows_bundle_does_not_hide_a_complete_one(self):
        resources = pathlib.Path(self.exes["path"]).parent / "codex-resources"
        resources.mkdir()
        for name in ("codex-windows-sandbox-setup.exe", "codex-command-runner.exe"):
            (resources / name).write_text("", encoding="utf-8")
        self.assertEqual(self.pick({"app": "0.169.1", "npm": "0.178.0", "path": "0.177.4"}), self.exes["path"])

    def test_standalone_is_found_without_an_updated_path(self):
        exe = self.root / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe"
        exe.parent.mkdir(parents=True)
        exe.write_text("", encoding="utf-8")
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.root), "APPDATA": str(self.root / "missing")}), \
                mock.patch.object(agents, "codex_app_exe", return_value=""), \
                mock.patch.object(agents.shutil, "which", return_value=None):
            self.assertEqual(agents.codex_candidates(), [str(exe.resolve())])

    def test_a_bin_link_is_resolved_before_locating_helpers(self):
        link = self.root / "linked-bin"
        target = pathlib.Path(self.exes["path"]).parent
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("directory symlinks are unavailable")
        self.assertEqual(agents.codex_paths.resolve_executable(str(link / "codex.exe")), str(pathlib.Path(self.exes["path"]).resolve()))

    def test_a_pre_release_ranks_below_its_release(self):
        self.assertEqual(self.pick({"app": "0.177.4-alpha.1", "npm": "0.177.4", "path": "0.163.0"}), self.exes["npm"])
        agents._CODEX = None
        agents._VERSIONS.clear()
        self.assertEqual(self.pick({"app": "0.177.4", "npm": "0.177.4-alpha.1", "path": "0.1.0"}), self.exes["app"])

    def test_a_tie_goes_to_the_old_order_and_unreadable_versions_to_the_first(self):
        self.assertEqual(self.pick({"app": "0.177.4", "npm": "0.177.4", "path": "0.177.4"}), self.exes["app"])
        agents._CODEX = None
        agents._VERSIONS.clear()
        self.assertEqual(self.pick({"app": None, "npm": None, "path": None}), self.exes["app"])

    def test_an_npm_shim_is_resolved_to_its_native_exe(self):
        native = self.root / "npm" / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai" / "codex-win32-x64" \
            / "vendor" / "x" / "bin" / "codex.exe"
        native.parent.mkdir(parents=True)
        native.write_text("", encoding="utf-8")
        self.assertEqual(agents._as_exe(str(self.root / "npm" / "codex.cmd")), str(native))
        self.assertEqual(agents._as_exe(str(self.root / "npm" / "nothing" / "codex.cmd")), "")

    def test_the_app_folder_with_the_highest_number_is_the_apps_candidate(self):
        apps = pathlib.Path(tempfile.mkdtemp(prefix="windowsapps-"))
        for v in ("26.1208.1.0", "26.1209.2433.0", "26.1209.900.0"):
            exe = apps / f"OpenAI.Codex_{v}_x64__abc" / "app" / "resources" / "codex.exe"
            exe.parent.mkdir(parents=True)
            exe.write_text("", encoding="utf-8")
        with mock.patch.object(agents, "WINDOWSAPPS", apps):
            self.assertIn("OpenAI.Codex_26.1209.2433.0_", agents.codex_app_exe())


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

    def test_the_accounts_list_never_rules_out_a_mapped_model(self):
        """The list is the last client's: an older Codex than the board's runs lacks the newer models."""
        with settings(), catalog(LUNA):
            self.assertEqual(config.codex_pick({"id": "ORCH"}), (ASTRA, "medium"))
            self.assertEqual(config.codex_pick({"id": "T1", "size": "small"}), (SOL, ""))
            self.assertEqual(continuity.model_unavailable("codex", ASTRA), "")
            self.assertEqual(continuity.model_for("codex", {"id": "ORCH"}), ASTRA)

    def test_a_refused_mapped_model_is_unavailable_and_gives_way_to_the_last_resort(self):
        self.addCleanup(config._refused.clear)
        config.refuse_codex_model(ASTRA)
        with settings(codex_model="gpt-last"), catalog(LUNA):
            self.assertIn("refused", continuity.model_unavailable("codex", ASTRA))
            self.assertEqual(config.codex_pick({"id": "ORCH"}), ("gpt-last", ""))

    def test_the_effort_of_a_run_follows_the_mapped_model_only(self):
        with settings(), catalog(LUNA):      # (a list without the model: medium stands)
            orch = {"id": "ORCH", "effort": "high", "cwd": str(TMP)}
            self.assertEqual(agents.thread_codex_effort(orch, ASTRA), "medium")
            self.assertEqual(agents.thread_codex_effort(orch, "gpt-own"), "high")
            args = agents.codex_exec_args(orch, config.codex_model(orch), "hi", [])
            self.assertIn("model_reasoning_effort=medium", args)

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

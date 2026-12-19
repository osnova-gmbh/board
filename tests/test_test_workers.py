"""Local checks run a fixed number of pytest workers the owner sets, never -n auto (32 workers, ~10 GB on their PC),
and every agent the board starts gets that number and keeps Git Bash from rewriting "/trunk merge"."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-workers-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, runs, runsettings

CODE = "import sys; sys.path.insert(0, 'scripts'); import pre_pr_check, pathlib; print(pre_pr_check.test_workers(pathlib.Path(sys.argv[1])))"


def check_workers(root, **env):
    clean = {k: v for k, v in os.environ.items() if k not in ("BOARD_TEST_WORKERS", "PYTEST_XDIST_AUTO_NUM_WORKERS")}
    p = subprocess.run([sys.executable, "-c", CODE, str(root)], cwd=HERE, capture_output=True, text=True,
                       env={**clean, **env}, timeout=60)
    return int(p.stdout.strip() or -1)


class TestWorkers(unittest.TestCase):
    def test_pre_pr_check_takes_the_setting_then_dotenv_then_six(self):
        root = pathlib.Path(tempfile.mkdtemp(dir=TMP))
        self.assertEqual(check_workers(root), 6)
        (root / ".env").write_text("BOARD_TEST_WORKERS=3  # fewer\n", encoding="utf-8")
        self.assertEqual(check_workers(root), 3)
        (root / "board-settings.json").write_text(json.dumps({"test_workers": 4}), encoding="utf-8")
        self.assertEqual(check_workers(root), 4)
        self.assertEqual(check_workers(root, BOARD_TEST_WORKERS="2"), 2)
        self.assertEqual(check_workers(root, BOARD_TEST_WORKERS="500"), 64)

    def test_pre_pr_check_never_asks_pytest_for_auto(self):
        src = (HERE / "scripts" / "pre_pr_check.py").read_text(encoding="utf-8")
        self.assertNotIn('"-n", "auto"', src)

    def test_the_settings_sheet_offers_it_and_agents_get_it(self):
        entry = runsettings.by_key("test_workers")
        self.assertEqual((entry["type"], entry["default"]), ("int", 6))
        settings = TMP / "settings.json"
        settings.write_text(json.dumps({"test_workers": 5}), encoding="utf-8")
        self.addCleanup(setattr, config, "SETTINGS_FILE", config.SETTINGS_FILE)
        config.SETTINGS_FILE = settings
        self.addCleanup(os.environ.__setitem__, "MSYS2_ARG_CONV_EXCL", os.environ.get("MSYS2_ARG_CONV_EXCL", ""))
        os.environ["MSYS2_ARG_CONV_EXCL"] = "/mine"
        saved = os.environ.pop("BOARD_TEST_WORKERS", None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, "BOARD_TEST_WORKERS", saved)
        env = runs.agent_env()
        self.assertEqual(env["PYTEST_XDIST_AUTO_NUM_WORKERS"], "5")
        self.assertEqual(env["MSYS2_ARG_CONV_EXCL"].split(";"), ["/mine", "/trunk", "/api/"])
        # a real Git Bash child keeps "/trunk merge" as written
        bash = pathlib.Path(r"C:\Program Files\Git\bin\bash.exe")
        if bash.exists():
            out = subprocess.run([str(bash), "-c", "python -c 'import sys; print(sys.argv[1])' '/trunk merge'"],
                                 capture_output=True, text=True, env=env, timeout=60).stdout.strip()
            self.assertEqual(out, "/trunk merge")


if __name__ == "__main__":
    unittest.main()

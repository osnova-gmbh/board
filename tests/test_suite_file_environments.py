"""A test file's import-time environment never reaches another test file of the same run.

pytest (and each xdist worker under --dist loadfile) imports every test file before it runs any. Many files set
BOARD_DATA, BOARD_SETTINGS and the like at import. Before tests/conftest.py gave each file its own environment, the
last file imported won: test_cloud_reviews_t625's BOARD_SETTINGS reached test_orch_intake whenever the two shared a
worker, its orchestrator became a Codex run and 36 tests failed on the Windows nightly (22 Dec 2026).
This runs a real pytest on a scratch suite that uses this conftest.
"""
import os
import pathlib
import subprocess
import sys
import tempfile

LEAKER = '''import os
os.environ["BOARD_SETTINGS"] = "from-the-leaking-file.json"
os.environ["BOARD_ONLY_IN_A"] = "a"
AT_IMPORT = os.environ["BOARD_SETTINGS"]


def test_the_file_runs_with_what_its_own_import_set():
    assert AT_IMPORT == "from-the-leaking-file.json"
    assert os.environ["BOARD_SETTINGS"] == "from-the-leaking-file.json"
    assert os.environ["BOARD_ONLY_IN_A"] == "a"
'''

READER = '''import os
AT_IMPORT = os.environ.get("BOARD_SETTINGS")
ONLY_IN_A_AT_IMPORT = os.environ.get("BOARD_ONLY_IN_A")


def test_another_files_import_reached_neither_this_import_nor_this_test():
    assert AT_IMPORT and AT_IMPORT.endswith("board-settings.json"), AT_IMPORT
    assert ONLY_IN_A_AT_IMPORT is None
    assert os.environ["BOARD_SETTINGS"] == AT_IMPORT
    assert "BOARD_ONLY_IN_A" not in os.environ
'''


def test_a_file_that_sets_board_settings_at_import_leaves_the_next_file_its_own_settings():
    suite = pathlib.Path(tempfile.mkdtemp(prefix="board-file-env-"))
    conftest = pathlib.Path(__file__).with_name("conftest.py")
    (suite / "conftest.py").write_text(conftest.read_text(encoding="utf-8"), encoding="utf-8")
    (suite / "test_a_sets_settings.py").write_text(LEAKER, encoding="utf-8")       # imported first (name order)
    (suite / "test_b_reads_settings.py").write_text(READER, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("BOARD_ONLY_IN_A", "PYTEST_CURRENT_TEST")}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly",
                        str(suite / "test_a_sets_settings.py"), str(suite / "test_b_reads_settings.py")],
                       cwd=suite, env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "2 passed" in r.stdout, r.stdout

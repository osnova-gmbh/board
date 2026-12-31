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


IMPORTER = '''import os
import test_a_sets_settings as a          # imported (and its BOARD_SETTINGS set) by the file collected before
AT_IMPORT = os.environ.get("BOARD_SETTINGS")


def test_a_file_importing_another_test_file_has_what_that_import_set():
    assert AT_IMPORT == a.AT_IMPORT == "from-the-leaking-file.json"
    assert os.environ["BOARD_SETTINGS"] == "from-the-leaking-file.json"
'''

FIRST_IMPORTER = '''import os
import test_z_sets_data                    # collected only later: imported here first


def test_the_first_importer_sees_its_import():
    assert os.environ["BOARD_DATA"] == "data-of-z"
'''

LATE = '''import os
os.environ["BOARD_DATA"] = "data-of-z"


def test_a_file_imported_first_by_another_still_runs_with_what_its_import_set():
    assert os.environ["BOARD_DATA"] == "data-of-z"
'''


def test_a_test_file_imported_by_another_keeps_its_environment_in_both_orders():
    """69 test files import another test file (its board, its helpers). Python runs that file once: whichever of the
    two files is collected second still needs the environment the first import set (Windows nightly, 22 Dec 2026:
    test_wait_and_prose_close found no BOARD_DATA when test_fewer_questions had been collected before it)."""
    suite = pathlib.Path(tempfile.mkdtemp(prefix="board-file-env-imports-"))
    conftest = pathlib.Path(__file__).with_name("conftest.py")
    (suite / "conftest.py").write_text(conftest.read_text(encoding="utf-8"), encoding="utf-8")
    files = {"test_a_sets_settings.py": LEAKER, "test_b_reads_settings.py": READER, "test_c_imports_a.py": IMPORTER,
             "test_m_imports_z_first.py": FIRST_IMPORTER, "test_z_sets_data.py": LATE}
    for name, text in files.items():
        (suite / name).write_text(text, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("BOARD_ONLY_IN_A", "PYTEST_CURRENT_TEST")}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly",
                        *(str(suite / name) for name in sorted(files))],
                       cwd=suite, env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "5 passed" in r.stdout, r.stdout


def test_a_test_file_imported_by_another_keeps_its_board_modules_in_both_orders():
    """When test A imports test B first and an unrelated test C reloads board.* before B is collected,
    B must still run with its own board.* modules in sys.modules (and vice versa in the reverse order)."""
    suite = pathlib.Path(tempfile.mkdtemp(prefix="board-file-boards-"))
    conftest = pathlib.Path(__file__).with_name("conftest.py")
    (suite / "conftest.py").write_text(conftest.read_text(encoding="utf-8"), encoding="utf-8")
    pkg = suite / "board"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "state.py").write_text("ITEMS = []\n", encoding="utf-8")
    (pkg / "lazy.py").write_text("def push(val):\n    from . import state\n    state.ITEMS.append(val)\n", encoding="utf-8")

    files = {
        "test_01_imports_base_first.py": (
            "import test_03_base as base\n"
            "import sys\n"
            "from board import state\n"
            "def test_importer_matches_base_board():\n"
            "    assert state is base.state is sys.modules['board.state']\n"
        ),
        "test_02_reloads_board.py": (
            "import sys\n"
            "for k in [n for n in sys.modules if n == 'board' or n.startswith('board.')]:\n"
            "    del sys.modules[k]\n"
            "from board import state\n"
            "def test_reloader_has_own_board():\n"
            "    assert state is sys.modules['board.state']\n"
        ),
        "test_03_base.py": (
            "import sys\n"
            "for k in [n for n in sys.modules if n == 'board' or n.startswith('board.')]:\n"
            "    del sys.modules[k]\n"
            "from board import lazy, state\n"
            "def test_base_lazy_import_uses_own_board():\n"
            "    state.ITEMS.clear()\n"
            "    lazy.push('handoff')\n"
            "    assert state.ITEMS == ['handoff']\n"
        ),
    }
    for name, text in files.items():
        (suite / name).write_text(text, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("BOARD_ONLY_IN_A", "PYTEST_CURRENT_TEST")}
    env["PYTHONPATH"] = str(suite)
    for order in (sorted(files), list(reversed(sorted(files)))):
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly",
                            *(str(suite / name) for name in order)],
                           cwd=suite, env=env, capture_output=True, text=True, timeout=180)
        assert r.returncode == 0, f"order={order}\n{r.stdout}{r.stderr}"
        assert "3 passed" in r.stdout, f"order={order}\n{r.stdout}"

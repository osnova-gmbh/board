"""The README's start and test commands are the ones that work: the board needs its declared dependencies (pydantic,
cryptography), so a plain `python -I server.py` on a clean python fails, and the README says `uv sync` first.
Run: uv run pytest tests/test_readme_install.py
"""
from __future__ import annotations

import ast
import os
import pathlib
import re
import subprocess
import sys
import tomllib
import venv

ROOT = pathlib.Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
# runs the documented entry file's imports (not its main): what the start command needs before it serves anything
LOAD_ENTRY = "import runpy, sys; runpy.run_path(sys.argv[1], run_name='board_entry')"


def _section_block(heading: str) -> list[str]:
    """The lines of the first code block under a README heading."""
    part = README.split(heading, 1)[1]
    block = re.search(r"```\n(.*?)```", part, re.S)
    assert block, heading
    return [line.strip() for line in block.group(1).splitlines() if line.strip()]


def _entry() -> pathlib.Path:
    """The file the README's start command runs."""
    command = _section_block("## ▶️ start me")[-1].split()
    assert command[:4] == ["uv", "run", "python", "-I"], command
    path = ROOT / command[4]
    assert path.is_file(), path
    return path


def _third_party_imports() -> set[str]:
    """Top-level modules the entry file and the board package import that are not the standard library nor its own."""
    own = {"board", *(p.stem for p in ROOT.glob("*.py"))}
    found: set[str] = set()
    for path in [_entry(), *sorted((ROOT / "board").rglob("*.py"))]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                found.add(node.module.split(".")[0])
    return {m for m in found if m not in sys.stdlib_module_names and m not in own}


def _declared() -> set[str]:
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    return {re.split(r"[<>=;!~ \[]", d, maxsplit=1)[0].strip().lower() for d in deps}


def test_the_start_section_installs_the_locked_dependencies_first():
    assert _section_block("## ▶️ start me") == ["uv sync", "uv run python -I server.py"]
    assert _section_block("## 🧪 tests")[0] == "uv sync"
    assert "standard-library core" not in README


def test_every_dependency_the_board_imports_is_declared_and_named():
    third_party = _third_party_imports()
    assert {"pydantic", "cryptography"} <= third_party
    # windows-only imports (winpty, zoneinfo data) are declared with a platform marker
    import_to_package = {"winpty": "pywinpty", "agent_engines": "agent-engines"}
    # PyYAML is optional at runtime: board/experiments/spec.py falls back to its built-in parser when the import fails
    # (it is a dev dependency, installed for the tests, not one the board needs to start)
    # psycopg_pool is imported only by the Postgres StoreBackend (board/store/backend.py), on its first connection, when
    # BOARD_STORE_BACKEND=postgres: the default SQLite board never needs it
    optional = {"yaml", "psycopg_pool"}
    missing = {m for m in third_party - optional if import_to_package.get(m, m).lower() not in _declared()}
    assert not missing, f"imported but not in pyproject.toml dependencies: {sorted(missing)}"
    for name in ("pydantic", "cryptography", "agent-engines"):
        assert f"`{name}`" in README


def test_the_documented_environment_starts_the_board_and_a_clean_python_does_not(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(BOARD_DATA=str(tmp_path / "data"), BOARD_NO_BROWSER="1")
    # the interpreter `uv run` gives this test is the synced .venv: the board's entry point imports there
    ok = subprocess.run([sys.executable, "-I", "-c", LOAD_ENTRY, str(_entry())], env=env, capture_output=True, text=True,
                        timeout=120, check=False)
    assert ok.returncode == 0, ok.stderr
    # a python with nothing installed (what a bare `python -I` start assumes) stops at a missing dependency
    clean = tmp_path / "clean"
    venv.EnvBuilder(with_pip=False).create(clean)
    exe = clean / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    bare = subprocess.run([str(exe), "-I", "-c", LOAD_ENTRY, str(_entry())], env=env, capture_output=True, text=True,
                          timeout=120, check=False)
    assert bare.returncode != 0
    assert "ModuleNotFoundError" in bare.stderr

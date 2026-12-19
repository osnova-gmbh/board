"""A test that makes a scratch repository never writes into the repository a git hook points at."""
import os
import pathlib
import subprocess
import sys
import tempfile


def _git(*args, cwd=None, env=None):
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout.strip()


def test_scratch_repo_git_in_a_test_leaves_the_hooks_repository_untouched():
    root = pathlib.Path(tempfile.mkdtemp(prefix="git-env-"))
    real = root / "real"
    real.mkdir()
    _git("init", "-q", "-b", "main", cwd=real)
    before = (real / ".git" / "config").read_text(encoding="utf-8")
    suite = root / "suite"
    suite.mkdir()
    conftest = pathlib.Path(__file__).with_name("conftest.py")
    (suite / "conftest.py").write_text(conftest.read_text(encoding="utf-8"), encoding="utf-8")
    (suite / "test_scratch.py").write_text(
        "import pathlib, subprocess, tempfile\n"
        "def test_scratch():\n"
        "    repo = pathlib.Path(tempfile.mkdtemp(prefix='scratch-'))\n"
        "    g = lambda *a: subprocess.run(['git', '-C', str(repo), *a], check=True, capture_output=True)\n"
        "    g('init', '-q', '-b', 'main')\n"
        "    g('config', 'user.name', 'test')\n"
        "    g('config', 'user.email', 'test@example.invalid')\n",
        encoding="utf-8")
    env = {**os.environ, "GIT_DIR": str(real / ".git"), "GIT_WORK_TREE": str(real)}   # what a pre-push hook exports
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(suite)],
                       cwd=suite, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    after = (real / ".git" / "config").read_text(encoding="utf-8")
    assert after == before
    assert "test@example.invalid" not in after and "bare = true" not in after

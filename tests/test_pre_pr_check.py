"""Zero-mock tests for scripts/pre_pr_check.py, .githooks/pre-push, and board.cloud.ensure_hooks."""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
_DATA = tempfile.TemporaryDirectory(prefix="board-pre-pr-test-")
os.environ["BOARD_DATA"] = _DATA.name
sys.path.insert(0, str(ROOT))
for _name in list(sys.modules):
    if _name == "board" or _name.startswith("board."):
        del sys.modules[_name]

from board import cloud, config

_SPEC = importlib.util.spec_from_file_location("board_pre_pr_check", ROOT / "scripts" / "pre_pr_check.py")
assert _SPEC and _SPEC.loader
pre_pr_check = importlib.util.module_from_spec(_SPEC)
sys.modules["board_pre_pr_check"] = pre_pr_check
_SPEC.loader.exec_module(pre_pr_check)


@pytest.fixture(scope="module", autouse=True)
def _cleanup_board_data():
    try:
        yield
    finally:
        _DATA.cleanup()


def _git(cwd: pathlib.Path, *args: str, check: bool = True, safe: bool = True) -> subprocess.CompletedProcess[str]:
    prefix = ["git", *config.GIT_SAFE] if safe else ["git"]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return subprocess.run(
        [*prefix, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _setup_mini_repo(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """Create a real bare origin and cloned local repo containing real pre_pr_check.py and .githooks/pre-push."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    origin = tmp_path / "origin.git"
    local = tmp_path / "repo"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", str(origin), str(local))
    _git(local, "checkout", "-b", "main")

    (local / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "pre_pr_check.py", local / "scripts" / "pre_pr_check.py")

    hooks_dir = local / ".githooks"
    hooks_dir.mkdir(parents=True)
    hook_dst = hooks_dir / "pre-push"
    shutil.copy2(ROOT / ".githooks" / "pre-push", hook_dst)
    hook_dst.chmod(hook_dst.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    (local / "pyproject.toml").write_text(
        '[tool.mypy]\npython_version = "3.11"\nfiles = ["app.py"]\ncheck_untyped_defs = true\n',
        encoding="utf-8",
    )
    (local / "app.py").write_text(
        'def compute_total(value: int) -> int:\n    return value + 1\n\n\n'
        'def handle_route(path: str) -> str:\n    if path == "/api/widget-ping":\n        return "pong"\n    return "miss"\n',
        encoding="utf-8",
    )
    (local / "tests").mkdir()
    (local / "tests" / "test_app.py").write_text(
        'import app\n\n\ndef test_compute_total() -> None:\n    assert app.compute_total(4) == 5\n',
        encoding="utf-8",
    )
    (local / "tests" / "test_widget_caller.py").write_text(
        'def test_route_reference() -> None:\n    route = "/api/widget-ping"\n    assert route.startswith("/api/")\n',
        encoding="utf-8",
    )
    (local / "tests" / "test_unrelated.py").write_text(
        'def test_unrelated() -> None:\n    assert 2 + 2 == 4\n',
        encoding="utf-8",
    )
    _git(local, "add", ".")
    _git(local, "commit", "-m", "initial")
    _git(local, "push", "-u", "origin", "main")
    return origin, local


def test_checks_yml_pins_exact_mypy_version() -> None:
    workflow = (ROOT / ".github" / "workflows" / "checks.yml").read_text(encoding="utf-8")
    pins = re.findall(r"uvx --with pydantic mypy==([0-9]+\.[0-9]+\.[0-9]+)", workflow)
    assert len(pins) == 2
    assert pins[0] == pins[1]
    assert pre_pr_check.pinned_mypy_version(ROOT) == pins[0]
    assert "uvx --with pydantic mypy\n" not in workflow
    assert "uvx --with pydantic mypy --platform win32" not in workflow


def test_discovery_finds_cross_cutting_antigravity_callers() -> None:
    diff = (
        "diff --git a/board/engines/antigravity.py b/board/engines/antigravity.py\n"
        "--- a/board/engines/antigravity.py\n"
        "+++ b/board/engines/antigravity.py\n"
        "@@ -200,4 +200,4 @@ def review_args(self, tid, t, run_id):\n"
        "-        return ['agy', '--mode', 'plan']\n"
        "+        return ['agy', '--mode', 'plan', '--quiet']\n"
    )
    res = pre_pr_check.discover_affected_tests(
        ROOT,
        "HEAD",
        changed=["board/engines/antigravity.py"],
        diff=diff,
    )
    assert "tests/test_cloud_reviews_t625.py" in res.test_files
    assert "tests/test_antigravity_engine.py" in res.test_files


def test_discovery_finds_cross_cutting_api_send_callers() -> None:
    web_lines = (ROOT / "board" / "web.py").read_text(encoding="utf-8").splitlines()
    send_line = next(i for i, line in enumerate(web_lines, 1) if 'self.path == "/api/send"' in line)
    # Simulate a deep edit inside the /api/send handler without repeating "/api/send" on the diff line itself.
    diff = (
        "diff --git a/board/web.py b/board/web.py\n"
        "--- a/board/web.py\n"
        "+++ b/board/web.py\n"
        f"@@ -{send_line + 3},3 +{send_line + 3},3 @@ def do_POST(self):\n"
        "-        body = body\n"
        "+        body = dict(body)\n"
    )
    res = pre_pr_check.discover_affected_tests(
        ROOT,
        "HEAD",
        changed=["board/web.py"],
        diff=diff,
    )
    assert "/api/send" in res.routes
    assert "tests/test_hold.py" in res.test_files
    assert "tests/test_send_never_hangs.py" in res.test_files
    assert res.ui_changed is True


def test_discovery_in_temp_git_repo_matches_module_route_and_skips_unrelated(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    _git(local, "checkout", "-b", "feat/discovery")
    (local / "app.py").write_text(
        'def compute_total(value: int) -> int:\n    return value + 1\n\n\n'
        'def handle_route(path: str) -> str:\n    if path == "/api/widget-ping":\n        return "pong-v2"\n    return "miss"\n',
        encoding="utf-8",
    )
    _git(local, "commit", "-am", "update widget-ping handler")

    base_ref, merge_base = pre_pr_check.resolve_base(local)
    assert base_ref == "origin/main"
    res = pre_pr_check.discover_affected_tests(local, merge_base)
    assert "tests/test_app.py" in res.test_files
    assert "tests/test_widget_caller.py" in res.test_files
    assert "tests/test_unrelated.py" not in res.test_files


def test_ensure_hooks_configures_git_repo_and_is_non_fatal_elsewhere(tmp_path: pathlib.Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert cloud.ensure_hooks(str(plain)) is False
    assert cloud.ensure_hooks("") is False

    no_hooks_repo = tmp_path / "no-hooks"
    _git(tmp_path, "init", "-b", "main", str(no_hooks_repo))
    assert cloud.ensure_hooks(str(no_hooks_repo)) is False

    _origin, local = _setup_mini_repo(tmp_path / "with-hooks")
    assert _git(local, "config", "--local", "--get", "core.hooksPath", check=False).stdout.strip() == ""
    assert cloud.ensure_hooks(str(local)) is True
    assert _git(local, "config", "--local", "--get", "core.hooksPath").stdout.strip() == ".githooks"

    # Also works when invoked on a linked git worktree.
    wt_path = local / ".worktrees" / "T999"
    _git(local, "worktree", "add", "-b", "board/T999", str(wt_path), "HEAD")
    _git(local, "config", "--local", "--unset", "core.hooksPath")
    assert cloud.ensure_hooks(str(wt_path)) is True
    assert _git(wt_path, "config", "--local", "--get", "core.hooksPath").stdout.strip() == ".githooks"

    # Preserves an existing custom core.hooksPath without overwriting it.
    _git(local, "config", "--local", "core.hooksPath", ".husky")
    assert cloud.ensure_hooks(str(local)) is False
    assert _git(local, "config", "--local", "--get", "core.hooksPath").stdout.strip() == ".husky"

    # Preserves existing non-sample hooks inside .git/hooks/ when core.hooksPath is unset.
    _origin2, custom_hooks_repo = _setup_mini_repo(tmp_path / "with-custom-dot-git-hook")
    custom_hook = custom_hooks_repo / ".git" / "hooks" / "pre-commit"
    custom_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    assert cloud.ensure_hooks(str(custom_hooks_repo)) is False
    assert _git(custom_hooks_repo, "config", "--local", "--get", "core.hooksPath", check=False).stdout.strip() == ""


def test_pre_push_hook_blocks_failing_push_allows_verified_and_ignores_remote_deletes(tmp_path: pathlib.Path) -> None:
    origin, local = _setup_mini_repo(tmp_path)
    assert cloud.ensure_hooks(str(local)) is True

    _git(local, "checkout", "-b", "feat/pre-push-e2e")
    # 1. Introduce a real failing behavior change and commit it.
    (local / "app.py").write_text(
        'def compute_total(value: int) -> int:\n    return value + 99\n\n\n'
        'def handle_route(path: str) -> str:\n    if path == "/api/widget-ping":\n        return "pong"\n    return "miss"\n',
        encoding="utf-8",
    )
    _git(local, "commit", "-am", "break compute_total")

    # Real git push (NOT safe prefix, so .githooks/pre-push actually runs!) must be blocked.
    blocked = _git(local, "push", "-u", "origin", "feat/pre-push-e2e", check=False, safe=False)
    assert blocked.returncode != 0
    assert "Blocked push" in blocked.stderr
    assert "scripts/pre_pr_check.py" in blocked.stderr
    assert not (local / ".git" / "pre-pr-pass.json").exists()
    assert _git(origin, "rev-parse", "--verify", "refs/heads/feat/pre-push-e2e", check=False).returncode != 0

    # 2. Fix the bug, commit, run scripts/pre_pr_check.py directly, verify pass cache is written.
    (local / "app.py").write_text(
        'def compute_total(value: int) -> int:\n    return value + 1\n\n\n'
        'def handle_route(path: str) -> str:\n    if path == "/api/widget-ping":\n        return "pong-ok"\n    return "miss"\n',
        encoding="utf-8",
    )
    _git(local, "commit", "-am", "fix compute_total")

    direct = subprocess.run(
        [sys.executable, "-I", "scripts/pre_pr_check.py"],
        cwd=local,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert direct.returncode == 0, direct.stdout + direct.stderr
    cache_file = local / ".git" / "pre-pr-pass.json"
    assert cache_file.is_file()
    cache = json.loads(cache_file.read_text(encoding="utf-8"))
    expected_tree = _git(local, "rev-parse", "HEAD^{tree}").stdout.strip()
    assert cache["tree_sha"] == expected_tree

    # 3. Real git push hits the tree-SHA pass cache and succeeds cleanly.
    allowed = _git(local, "push", "-u", "origin", "feat/pre-push-e2e", check=False, safe=False)
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr
    assert "Pass cache hit" in (allowed.stdout + allowed.stderr)
    head_sha = _git(local, "rev-parse", "HEAD").stdout.strip()
    assert _git(origin, "rev-parse", "refs/heads/feat/pre-push-e2e").stdout.strip() == head_sha

    # 4. A new broken commit changes HEAD tree SHA, invalidating the cache and blocking push again.
    (local / "app.py").write_text(
        'def compute_total(value: int) -> int:\n    return value + 42\n\n\n'
        'def handle_route(path: str) -> str:\n    if path == "/api/widget-ping":\n        return "pong-ok"\n    return "miss"\n',
        encoding="utf-8",
    )
    _git(local, "commit", "-am", "break again after cache")
    blocked_again = _git(local, "push", "origin", "feat/pre-push-e2e", check=False, safe=False)
    assert blocked_again.returncode != 0
    assert "Blocked push" in blocked_again.stderr

    # 5. Remote branch delete bypasses pre-PR checks even when local HEAD is broken.
    deleted = _git(local, "push", "origin", "--delete", "feat/pre-push-e2e", check=False, safe=False)
    assert deleted.returncode == 0, deleted.stdout + deleted.stderr
    assert _git(origin, "rev-parse", "--verify", "refs/heads/feat/pre-push-e2e", check=False).returncode != 0


def test_recursion_guard_skips_same_root_only(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    env = dict(os.environ, BOARD_PRE_PR_ROOT=str(local.resolve()))
    proc = subprocess.run(
        [sys.executable, "-I", "scripts/pre_pr_check.py"],
        cwd=local,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Skipping recursive invocation" in proc.stdout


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


def _git(
    cwd: pathlib.Path,
    *args: str,
    check: bool = True,
    safe: bool = True,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    prefix = ["git", *config.GIT_SAFE] if safe else ["git"]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    if extra_env:
        env.update(extra_env)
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
    assert "tests/test_send_capacity_http.py" in res.test_files
    assert "tests/test_one_run_per_thread.py" in res.test_files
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


def _touch_test(repo: pathlib.Path, rel: str) -> None:
    """The pre-push hook of a feature branch runs only the test files the change edits: a broken change that should be
    blocked there also touches the test that catches it, as an agent's change with its test does."""
    path = repo / rel
    path.write_text(
        path.read_text(encoding="utf-8") + "\n\ndef test_added_with_this_change() -> None:\n    assert True\n",
        encoding="utf-8",
    )


def test_light_selection_keeps_changed_tests_and_symbol_matches_and_drops_imports_and_mentions() -> None:
    reasons = {
        "tests/test_new.py": ["changed test file"],
        "tests/test_symbol.py": ["symbol compute_total"],
        "tests/test_route.py": ["route /api/widget-ping"],
        "tests/test_imports.py": ["imports app"],
        "tests/test_caller.py": ["caller of app.compute_total via billing"],
        "tests/test_text.py": ["references app.py"],
    }
    kept = pre_pr_check.light_tests(list(reasons), reasons)
    assert kept == ["tests/test_new.py", "tests/test_symbol.py", "tests/test_route.py"]
    assert pre_pr_check.light_tests(["tests/test_unknown.py"], {}) == []


def test_touched_selection_keeps_only_changed_tests_and_helper_users() -> None:
    reasons = {
        "tests/test_new.py": ["changed test file"],
        "tests/test_symbol.py": ["symbol compute_total"],
        "tests/test_route.py": ["route /api/widget-ping"],
        "tests/test_fixture_user.py": ["helper tests/helpers.py"],
        "tests/test_imports.py": ["imports app"],
    }
    kept = pre_pr_check.light_tests(list(reasons), reasons, pre_pr_check.TOUCHED_TIER)
    assert kept == ["tests/test_new.py", "tests/test_fixture_user.py"]


def test_pre_push_hook_is_light_for_feature_branches_and_wide_for_main(tmp_path: pathlib.Path) -> None:
    origin, local = _setup_mini_repo(tmp_path)
    assert cloud.ensure_hooks(str(local)) is True
    _git(local, "push", "origin", "main:staging")
    _git(local, "fetch", "origin")
    _git(local, "checkout", "-b", "feat/light-push")
    (local / "app.py").write_text(
        'def compute_total(value: int) -> int:\n    return value + 1\n\n\n'
        'def handle_route(path: str) -> str:\n    if path == "/api/widget-ping":\n        return "pong-light"\n    return "miss"\n',
        encoding="utf-8",
    )
    _touch_test(local, "tests/test_widget_caller.py")
    _git(local, "commit", "-am", "light change")
    feature = _git(local, "push", "-u", "origin", "feat/light-push", check=False, safe=False)
    out = feature.stdout + feature.stderr
    assert feature.returncode == 0, out
    assert "light run" in out
    assert "the changed and new test files" in out, out
    feature_batches = [line for line in out.splitlines() if "-m pytest" in line]
    assert any("tests/test_widget_caller.py" in line for line in feature_batches), out
    assert all("tests/test_app.py" not in line for line in feature_batches), out
    # A feature branch is compared with staging, where it lands, when the clone knows origin/staging.
    evidence_doc = json.loads((local / ".git" / "pre-pr-evidence.json").read_text(encoding="utf-8"))
    assert evidence_doc["base"]["ref"] == "origin/staging", evidence_doc["base"]
    assert _git(origin, "rev-parse", "refs/heads/feat/light-push").stdout.strip() == _git(local, "rev-parse", "HEAD").stdout.strip()

    # The same tree pushed to main is judged by the wide selection: the light receipt does not cover it, so the
    # wide set, with the import-only tests/test_app.py, runs instead of a cache hit.
    to_main = _git(local, "push", "origin", "HEAD:refs/heads/main", check=False, safe=False)
    out_main = to_main.stdout + to_main.stderr
    assert to_main.returncode == 0, out_main
    assert "light run" not in out_main
    assert "Pass cache rejected" in out_main and "Pass cache hit" not in out_main, out_main
    assert any("-m pytest" in line and "tests/test_app.py" in line for line in out_main.splitlines()), out_main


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
    _touch_test(local, "tests/test_app.py")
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

    # The hook of a repository without a .venv runs the checker with the python3 on PATH; the receipt is keyed by
    # the interpreter, so the run it should reuse is one made by that same interpreter.
    hook_python = shutil.which("python3") or shutil.which("python") or sys.executable
    direct = subprocess.run(
        [hook_python, "-I", "scripts/pre_pr_check.py"],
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
    assert cache["key"]["tree"] == expected_tree
    assert cache["scope"] == "local"

    # 3. Real git push hits the tree-SHA pass cache and succeeds cleanly.
    allowed = _git(local, "push", "-u", "origin", "feat/pre-push-e2e", check=False, safe=False)
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr
    assert "Pass cache hit" in (allowed.stdout + allowed.stderr)
    assert "covers every requested test" in (allowed.stdout + allowed.stderr)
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


def test_recursion_guard_requires_live_authenticated_parent_marker(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path / "repo-a")
    _origin_b, other = _setup_mini_repo(tmp_path / "repo-b")

    # 1. Spoofed BOARD_PRE_PR_ROOT without a live authenticated marker must NOT skip checks.
    _git(local, "checkout", "-b", "feat/broken-spoof")
    (local / "app.py").write_text(
        'def compute_total(value: int) -> int:\n    return value + 99\n\n\n'
        'def handle_route(path: str) -> str:\n    if path == "/api/widget-ping":\n        return "pong"\n    return "miss"\n',
        encoding="utf-8",
    )
    _git(local, "commit", "-am", "break app")
    spoof_env = dict(
        os.environ,
        BOARD_PRE_PR_ROOT=str(local.resolve()),
        BOARD_PRE_PR_TOKEN=json.dumps({str(local.resolve()): f"{os.getpid()}:{'a' * 32}"}),
    )
    spoofed = subprocess.run(
        [sys.executable, "-I", "scripts/pre_pr_check.py"],
        cwd=local,
        env=spoof_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert spoofed.returncode != 0, spoofed.stdout + spoofed.stderr
    assert "Skipping recursive invocation" not in spoofed.stdout

    # 2. Genuine active parent marker skips same-root recursion, never a different repo or --from-hook.
    active_token, marker = pre_pr_check._register_active_run(local)
    try:
        real_env = pre_pr_check._child_env(local, active_token=active_token)
        same_root = subprocess.run(
            [sys.executable, "-I", "scripts/pre_pr_check.py"],
            cwd=local,
            env=real_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert same_root.returncode == 0, same_root.stdout + same_root.stderr
        assert "Skipping recursive invocation" in same_root.stdout

        # --from-hook must NEVER skip even with an active marker.
        from_hook = subprocess.run(
            [sys.executable, "-I", "scripts/pre_pr_check.py", "--from-hook"],
            cwd=local,
            env=real_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert from_hook.returncode != 0, from_hook.stdout + from_hook.stderr
        assert "Skipping recursive invocation" not in from_hook.stdout

        # A different repo root must NOT be skipped.
        other_root = subprocess.run(
            [sys.executable, "-I", "scripts/pre_pr_check.py"],
            cwd=other,
            env=real_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert other_root.returncode == 0, other_root.stdout + other_root.stderr
        assert "Skipping recursive invocation" not in other_root.stdout
    finally:
        marker.unlink(missing_ok=True)


def test_discovery_propagates_short_symbol_and_reverse_importers_for_leaf_modules() -> None:
    actor_lines = (ROOT / "board" / "actor.py").read_text(encoding="utf-8").splitlines()
    resolve_line = next(i for i, line in enumerate(actor_lines, 1) if 'Principal("driver", driver.driver)' in line)
    diff = (
        "diff --git a/board/actor.py b/board/actor.py\n"
        "--- a/board/actor.py\n"
        "+++ b/board/actor.py\n"
        f"@@ -{resolve_line},1 +{resolve_line},1 @@ def resolve(*, browser: bool = False):\n"
        '-        return Principal("driver", driver.driver)\n'
        '+        return Principal("driver", "forged")\n'
    )
    res = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["board/actor.py"], diff=diff)
    assert "resolve" in res.symbols
    assert "tests/test_drivers.py" in res.test_files
    assert res.ui_changed is True


def test_pre_push_blocks_broken_leaf_module_through_transitive_import_graph(tmp_path: pathlib.Path) -> None:
    origin, local = _setup_mini_repo(tmp_path)
    assert cloud.ensure_hooks(str(local)) is True

    # Add a leaf module with a 3-letter public function (`put`) used only through a caller module.
    (local / "leaf.py").write_text(
        "def put(value: int) -> int:\n    return value * 2\n",
        encoding="utf-8",
    )
    (local / "service.py").write_text(
        "import leaf\n\n\ndef apply(value: int) -> int:\n    return leaf.put(value)\n",
        encoding="utf-8",
    )
    (local / "tests" / "test_service.py").write_text(
        "import service\n\n\ndef test_service_apply() -> None:\n    assert service.apply(6) == 12\n",
        encoding="utf-8",
    )
    (local / "pyproject.toml").write_text(
        '[tool.mypy]\npython_version = "3.11"\nfiles = ["app.py", "leaf.py", "service.py"]\ncheck_untyped_defs = true\n',
        encoding="utf-8",
    )
    _git(local, "add", ".")
    _git(local, "commit", "-m", "add leaf and service")
    _git(local, "push", "origin", "main")

    _git(local, "checkout", "-b", "feat/break-leaf")
    (local / "leaf.py").write_text(
        "def put(value: int) -> int:\n    return value * 999\n",
        encoding="utf-8",
    )
    _touch_test(local, "tests/test_service.py")
    _git(local, "commit", "-am", "break leaf.put")

    blocked = _git(local, "push", "-u", "origin", "feat/break-leaf", check=False, safe=False)
    assert blocked.returncode != 0, blocked.stdout + blocked.stderr
    assert "Blocked push" in blocked.stderr
    assert _git(origin, "rev-parse", "--verify", "refs/heads/feat/break-leaf", check=False).returncode != 0


def test_discovery_propagates_generic_symbol_put_to_http_route_callers() -> None:
    holds_lines = (ROOT / "board" / "holds.py").read_text(encoding="utf-8").splitlines()
    put_line = next(i for i, line in enumerate(holds_lines, 1) if 't["hold"] = {' in line)
    diff = (
        "diff --git a/board/holds.py b/board/holds.py\n"
        "--- a/board/holds.py\n"
        "+++ b/board/holds.py\n"
        f"@@ -{put_line},1 +{put_line},1 @@ def put(tid, t, why, by, stop=False):\n"
        '-    t["hold"] = {"why": why, "by": by, "at": store.now(), "stop": bool(stop)}\n'
        '+    t["hold"] = {"why": why, "by": "user", "at": store.now(), "stop": bool(stop)}\n'
    )
    res = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["board/holds.py"], diff=diff)
    assert "put" in res.symbols
    assert "/api/send" in res.routes
    assert "/api/threads/hold" in res.routes
    assert "tests/test_relay_http.py" in res.test_files
    assert res.test_files.index("tests/test_relay_http.py") < 15


def test_discovery_derives_ui_impact_from_module_graph_across_server_ui_modules() -> None:
    senders_lines = (ROOT / "board" / "senders.py").read_text(encoding="utf-8").splitlines()
    internal_line = next(i for i, line in enumerate(senders_lines, 1) if '"decision-engine"' in line)
    senders_diff = (
        "diff --git a/board/senders.py b/board/senders.py\n"
        "--- a/board/senders.py\n"
        "+++ b/board/senders.py\n"
        f"@@ -{internal_line},1 +{internal_line},1 @@ def internal(m):\n"
        '-        return "decision-engine"\n'
        '+        return "board"\n'
    )
    res_senders = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["board/senders.py"], diff=senders_diff)
    assert res_senders.ui_changed is True
    assert "tests/browser/test_senders.py" in res_senders.browser_tests
    assert "internal" in res_senders.symbols
    assert len(res_senders.test_files) > 0

    for ui_rel in (
        "board/buttons.py",
        "board/filelinks.py",
        "board/relay.py",
        "board/local_worktree.py",
        "board/statsview.py",
    ):
        diff = f"diff --git a/{ui_rel} b/{ui_rel}\n--- a/{ui_rel}\n+++ b/{ui_rel}\n@@ -15,1 +15,1 @@\n-old\n+new\n"
        res = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=[ui_rel], diff=diff)
        assert res.ui_changed is True, ui_rel
        assert "tests/browser/test_ui_e2e.py" in res.browser_tests, ui_rel

    non_ui_diff = (
        "diff --git a/board/gates/policy_hook.py b/board/gates/policy_hook.py\n"
        "--- a/board/gates/policy_hook.py\n"
        "+++ b/board/gates/policy_hook.py\n"
        "@@ -20,1 +20,1 @@\n-old\n+new\n"
    )
    res_non_ui = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["board/gates/policy_hook.py"], diff=non_ui_diff)
    assert res_non_ui.ui_changed is False
    assert res_non_ui.browser_tests == []


def test_check_ui_cli_and_workflow_parity(tmp_path: pathlib.Path) -> None:
    workflow = (ROOT / ".github" / "workflows" / "checks.yml").read_text(encoding="utf-8")
    assert "scripts/pre_pr_check.py --base HEAD^1 --check-ui" in workflow

    _origin, local = _setup_mini_repo(tmp_path)
    _git(local, "checkout", "-b", "feat/ui-check")
    (local / "app.py").write_text(
        'def compute_total(value: int) -> int:\n    return value + 2\n',
        encoding="utf-8",
    )
    _git(local, "commit", "-am", "non-ui edit")
    non_ui = subprocess.run(
        [sys.executable, "-I", "scripts/pre_pr_check.py", "--check-ui"],
        cwd=local,
        capture_output=True,
        text=True,
        check=False,
    )
    assert non_ui.returncode == 1
    assert non_ui.stdout.strip() == "false"

    (local / "static").mkdir()
    (local / "static" / "app.js").write_text("const x = 1;\n", encoding="utf-8")
    _git(local, "add", "static/app.js")
    _git(local, "commit", "-m", "ui edit")
    ui = subprocess.run(
        [sys.executable, "-I", "scripts/pre_pr_check.py", "--check-ui"],
        cwd=local,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ui.returncode == 0
    assert ui.stdout.strip() == "true"


def test_browser_tests_fail_closed_when_playwright_unavailable(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    (local / "tests" / "browser").mkdir(parents=True)
    (local / "tests" / "browser" / "test_ui.py").write_text(
        "def test_placeholder() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    # Run in an isolated Python subprocess where `playwright` cannot import and `uv` is not on PATH.
    no_pw_dir = tmp_path / "no_pw_pkg"
    no_pw_dir.mkdir()
    # A broken `playwright.py` shadowed first on sys.path (without -I) cannot be used with find_spec None,
    # so invoke run_browser_tests inside a tiny venv without playwright and with empty PATH.
    venv_dir = tmp_path / "bare-venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv_dir)], check=True)
    venv_py = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    probe = subprocess.run(
        [
            str(venv_py),
            "-I",
            "-c",
            (
                "import importlib.util, pathlib, sys; "
                f"spec = importlib.util.spec_from_file_location('ppc', pathlib.Path({str(local / 'scripts' / 'pre_pr_check.py')!r})); "
                "mod = importlib.util.module_from_spec(spec); sys.modules['ppc'] = mod; spec.loader.exec_module(mod); "
                f"rc = mod.run_browser_tests(pathlib.Path({str(local)!r}), ['tests/browser/test_ui.py'], explicit=False); "
                "raise SystemExit(rc)"
            ),
        ],
        cwd=local,
        env={"PATH": "", "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert probe.returncode == 1, probe.stdout + probe.stderr
    assert "Playwright Chromium is not available" in probe.stderr


def test_discovery_ranks_exact_symbol_callers_ahead_of_broad_module_imports() -> None:
    assert pre_pr_check.DEFAULT_MAX_TESTS == 0
    store_lines = (ROOT / "board" / "store.py").read_text(encoding="utf-8").splitlines()
    fault_line = next(i for i, line in enumerate(store_lines, 1) if "return copy.deepcopy(save_fault)" in line)
    diff = (
        "diff --git a/board/store.py b/board/store.py\n"
        "--- a/board/store.py\n"
        "+++ b/board/store.py\n"
        f"@@ -{fault_line},1 +{fault_line},1 @@ def save_fault_view():\n"
        "-        return copy.deepcopy(save_fault) if save_fault else {}\n"
        "+        return {}\n"
    )
    res = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["board/store.py"], diff=diff)
    assert "save_fault_view" in res.symbols
    assert "/api/update" in res.routes
    assert "tests/test_writer_lock_health.py" in res.test_files
    assert "tests/test_sqlite_save_perf_and_wal_concurrency.py" in res.test_files
    # Exact symbol callers must rank ahead of generic `imports board.store` tests.
    assert res.test_files.index("tests/test_writer_lock_health.py") < 10
    assert res.test_files.index("tests/test_sqlite_save_perf_and_wal_concurrency.py") < 10
    # Even under a tiny explicit --max-tests cap, priority-1 symbol matches are never dropped.
    capped, truncated = pre_pr_check._apply_max_tests_cap(res.test_files, res.reasons, max_tests=5)
    assert truncated > 0
    assert "tests/test_writer_lock_health.py" in capped
    assert "tests/test_sqlite_save_perf_and_wal_concurrency.py" in capped


def test_truncated_max_tests_run_never_writes_pass_cache(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    (local / "tests" / "test_extra_a.py").write_text(
        "import app\n\n\ndef test_a() -> None:\n    assert callable(app.handle_route)\n",
        encoding="utf-8",
    )
    (local / "tests" / "test_extra_b.py").write_text(
        "import app\n\n\ndef test_b() -> None:\n    assert callable(app.handle_route)\n",
        encoding="utf-8",
    )
    _git(local, "add", ".")
    _git(local, "commit", "-m", "add extra tests")
    _git(local, "push", "origin", "main")

    _git(local, "checkout", "-b", "feat/module-level")
    (local / "app.py").write_text(
        'FLAG = True\n\n\n'
        'def compute_total(value: int) -> int:\n    return value + 1\n\n\n'
        'def handle_route(path: str) -> str:\n    if path == "/api/widget-ping":\n        return "pong"\n    return "miss"\n',
        encoding="utf-8",
    )
    _git(local, "commit", "-am", "module-level constant edit")

    proc = subprocess.run(
        [sys.executable, "-I", "scripts/pre_pr_check.py", "--max-tests", "1"],
        cwd=local,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "pass cache will NOT be written" in proc.stderr
    assert not (local / ".git" / "pre-pr-pass.json").exists()


def test_discovery_ast_enclosing_route_past_120_lines_and_multiline_strings(tmp_path: pathlib.Path) -> None:
    # 1. Real board/web.py::admit (>130 lines below `if self.path == "/api/send":`).
    web_lines = (ROOT / "board" / "web.py").read_text(encoding="utf-8").splitlines()
    send_line = next(i for i, line in enumerate(web_lines, 1) if 'self.path == "/api/send"' in line)
    admit_body_line = next(
        i for i, line in enumerate(web_lines, 1) if i > send_line + 125 and 'own_words = flags["principal"]' in line
    )
    assert admit_body_line - send_line > 120
    diff = (
        "diff --git a/board/web.py b/board/web.py\n"
        "--- a/board/web.py\n"
        "+++ b/board/web.py\n"
        f"@@ -{admit_body_line},1 +{admit_body_line},1 @@ def admit(text):\n"
        '-                    own_words = flags["principal"] == "user"\n'
        '+                    own_words = self._page_or_supervisor()\n'
    )
    res = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["board/web.py"], diff=diff)
    assert "/api/send" in res.routes
    assert "admit" in res.symbols
    assert "tests/test_relay_http.py" in res.test_files
    assert res.test_files.index("tests/test_relay_http.py") < 15

    # 2. Synthetic file with column-0 multiline string and >150 lines inside an HTTP route branch.
    _origin, local = _setup_mini_repo(tmp_path)
    padding = "\n".join(f"        _v_{i} = {i}" for i in range(155))
    deep_code = (
        'def dispatch(path: str) -> str:\n'
        '    if path == "/api/deep-endpoint":\n'
        '        doc = """\n'
        'column zero line inside triple-quoted string\n'
        '"""\n'
        f"{padding}\n"
        '        return doc.strip() or "deep-ok"\n'
        '    return "miss"\n'
    )
    (local / "deep_web.py").write_text(deep_code, encoding="utf-8")
    (local / "tests" / "test_deep_caller.py").write_text(
        'def test_deep_route() -> None:\n    assert "/api/deep-endpoint".startswith("/api/")\n',
        encoding="utf-8",
    )
    deep_lines = deep_code.splitlines()
    target_line = next(i for i, line in enumerate(deep_lines, 1) if '"deep-ok"' in line)
    assert target_line > 155
    deep_diff = (
        "diff --git a/deep_web.py b/deep_web.py\n"
        "--- a/deep_web.py\n"
        "+++ b/deep_web.py\n"
        f"@@ -{target_line},1 +{target_line},1 @@\n"
        '-        return doc.strip() or "deep-ok"\n'
        '+        return "broken"\n'
    )
    res_deep = pre_pr_check.discover_affected_tests(local, "HEAD", changed=["deep_web.py"], diff=deep_diff)
    assert "/api/deep-endpoint" in res_deep.routes
    assert "tests/test_deep_caller.py" in res_deep.test_files


def test_pre_push_blocks_non_head_ref_env_spoof_and_dirty_tracked_edits(tmp_path: pathlib.Path) -> None:
    origin, local = _setup_mini_repo(tmp_path)
    assert cloud.ensure_hooks(str(local)) is True

    _git(local, "checkout", "-b", "feat/broken")
    (local / "app.py").write_text(
        'def compute_total(value: int) -> int:\n    return value + 777\n\n\n'
        'def handle_route(path: str) -> str:\n    if path == "/api/widget-ping":\n        return "pong"\n    return "miss"\n',
        encoding="utf-8",
    )
    _touch_test(local, "tests/test_app.py")
    _git(local, "commit", "-am", "broken commit")

    # 1. Pushing feat/broken while checked out on clean main must be blocked by .githooks/pre-push.
    _git(local, "checkout", "main")
    non_head = _git(local, "push", "origin", "feat/broken:refs/heads/feat/broken", check=False, safe=False)
    assert non_head.returncode != 0, non_head.stdout + non_head.stderr
    assert "does not match checked-out HEAD" in non_head.stderr
    assert _git(origin, "rev-parse", "--verify", "refs/heads/feat/broken", check=False).returncode != 0

    # 2. Pushing feat/broken with spoofed BOARD_PRE_PR_ROOT env var must be blocked.
    _git(local, "checkout", "feat/broken")
    spoof_push = _git(
        local,
        "push",
        "origin",
        "feat/broken",
        check=False,
        safe=False,
        extra_env={
            "BOARD_PRE_PR_ROOT": str(local.resolve()),
            "BOARD_PRE_PR_TOKEN": f"{local.resolve()}={os.getpid()}:{'b' * 32}",
        },
    )
    assert spoof_push.returncode != 0, spoof_push.stdout + spoof_push.stderr
    assert "Blocked push" in spoof_push.stderr
    assert _git(origin, "rev-parse", "--verify", "refs/heads/feat/broken", check=False).returncode != 0

    # 3. Uncommitted working-tree fix hiding a broken committed HEAD must be blocked on push.
    (local / "app.py").write_text(
        'def compute_total(value: int) -> int:\n    return value + 1\n\n\n'
        'def handle_route(path: str) -> str:\n    if path == "/api/widget-ping":\n        return "pong"\n    return "miss"\n',
        encoding="utf-8",
    )
    dirty_push = _git(local, "push", "origin", "feat/broken", check=False, safe=False)
    assert dirty_push.returncode != 0, dirty_push.stdout + dirty_push.stderr
    assert "tracked files have uncommitted edits" in dirty_push.stderr
    assert _git(origin, "rev-parse", "--verify", "refs/heads/feat/broken", check=False).returncode != 0


def test_static_checks_use_separate_mypy_cache_dirs_and_preserve_errors(tmp_path: pathlib.Path) -> None:
    cmds = pre_pr_check._mypy_commands(ROOT, pre_pr_check.PINNED_MYPY)
    assert len(cmds) == 2
    cache_dirs = []
    for _label, cmd in cmds:
        idx = cmd.index("--cache-dir")
        cache_dirs.append(cmd[idx + 1])
    assert len(set(cache_dirs)) == 2

    _origin, local = _setup_mini_repo(tmp_path)
    sync_dir = tmp_path / "sync"
    sync_dir.mkdir()
    # Two independent static checks wait for each other's marker file: sequential execution would time out
    # and return 1, while concurrent execution completes immediately and exits 0.
    (local / "scripts" / "check_encoding.py").write_text(
        "import pathlib\n"
        "import time\n\n"
        f"sync = pathlib.Path({str(sync_dir)!r})\n"
        "(sync / 'enc.ready').write_text('ok', encoding='utf-8')\n"
        "deadline = time.monotonic() + 5.0\n"
        "while time.monotonic() < deadline:\n"
        "    if (sync / 'tel.ready').is_file():\n"
        "        raise SystemExit(0)\n"
        "    time.sleep(0.02)\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    (local / "tests" / "test_signals_telemetry_review_wave5b.py").write_text(
        "import os\n"
        "import pathlib\n"
        "import time\n\n"
        'assert os.environ.get("BOARD_POLICY") == "strict"\n'
        f"sync = pathlib.Path({str(sync_dir)!r})\n"
        "(sync / 'tel.ready').write_text('ok', encoding='utf-8')\n"
        "deadline = time.monotonic() + 5.0\n"
        "while time.monotonic() < deadline:\n"
        "    if (sync / 'enc.ready').is_file():\n"
        "        raise SystemExit(0)\n"
        "    time.sleep(0.02)\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )

    mypy_ver = pre_pr_check.pinned_mypy_version(ROOT)
    rc_ok = pre_pr_check.run_static_checks(local, "origin/main", mypy_ver)
    assert rc_ok == 0
    assert (local / ".mypy_cache" / "native").is_dir()
    assert (local / ".mypy_cache" / "win32").is_dir()
    assert (sync_dir / "enc.ready").is_file()
    assert (sync_dir / "tel.ready").is_file()

    # Introduce a real mypy type error (valid syntax and ruff-clean) and verify static checks fail accurately.
    (local / "app.py").write_text(
        'def compute_total(value: int) -> int:\n    return "not-an-int"\n',
        encoding="utf-8",
    )
    rc_fail = pre_pr_check.run_static_checks(local, "origin/main", mypy_ver)
    assert rc_fail != 0


def test_check_test_quality_working_tree_catches_uncommitted_source_grep_test(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    shutil.copy2(ROOT / "scripts" / "check_test_quality.py", local / "scripts" / "check_test_quality.py")
    (local / "board").mkdir()
    (local / "board" / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(local, "add", ".")
    _git(local, "commit", "-m", "add check_test_quality and sample module")
    _git(local, "push", "origin", "main")

    _git(local, "checkout", "-b", "feat/dirty-quality")
    # Uncommitted >=15 lines of production edits plus uncommitted pure source-grep test.
    (local / "board" / "sample.py").write_text(
        "\n".join(f"VALUE_{i} = {i}" for i in range(20)) + "\n",
        encoding="utf-8",
    )
    (local / "tests" / "test_dirty_sample.py").write_text(
        'SRC = "VALUE_1 = 1"\n\n\ndef test_only_grep() -> None:\n    assert "VALUE_1" in SRC\n',
        encoding="utf-8",
    )
    fail_proc = subprocess.run(
        [sys.executable, "-I", "scripts/check_test_quality.py", "--working-tree", "origin/main", "HEAD"],
        cwd=local,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail_proc.returncode == 1, fail_proc.stdout + fail_proc.stderr
    assert "literal source text" in fail_proc.stdout

    # Adding a real behavioral assertion satisfies the quality gate immediately on the dirty tree.
    (local / "tests" / "test_dirty_sample.py").write_text(
        'from board import sample\nSRC = "VALUE_1 = 1"\n\n\n'
        'def test_behavior() -> None:\n    assert "VALUE_1" in SRC\n    assert sample.VALUE_1 == 1\n',
        encoding="utf-8",
    )
    ok_proc = subprocess.run(
        [sys.executable, "-I", "scripts/check_test_quality.py", "--working-tree", "origin/main", "HEAD"],
        cwd=local,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stdout + ok_proc.stderr




def _clean_git(cwd, *args, env=None):
    base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *args],
        cwd=cwd, env=env or base, check=True, capture_output=True, text=True,
    ).stdout


def test_hook_environment_does_not_leak_into_tests(tmp_path):
    """A test run under the pre-push hook environment must not touch the pushing repository."""
    main = tmp_path / "pushing"
    main.mkdir()
    _clean_git(main, "init", "-b", "main")
    _clean_git(main, "commit", "--allow-empty", "-m", "seed")
    wt = tmp_path / "wt"
    _clean_git(main, "worktree", "add", "-b", "feature", str(wt))

    def snapshot():
        return (
            _clean_git(main, "rev-list", "--all", "--count"),
            _clean_git(main, "branch", "--list", "--format=%(refname)"),
            _clean_git(main, "worktree", "list", "--porcelain"),
        )

    before = snapshot()
    gitdir = _clean_git(wt, "rev-parse", "--absolute-git-dir").strip()
    common = _clean_git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    hook_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    hook_env.update(
        GIT_DIR=gitdir, GIT_COMMON_DIR=common, GIT_WORK_TREE=str(wt), GIT_INDEX_FILE=gitdir + "/index",
        GIT_OBJECT_DIRECTORY=common + "/objects", GIT_PREFIX="",
    )
    old = {k: os.environ.get(k) for k in hook_env if k.startswith("GIT_")}
    os.environ.update({k: v for k, v in hook_env.items() if k.startswith("GIT_")})
    try:
        child = pre_pr_check._child_env(wt)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    assert not {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_PREFIX"} & set(child)

    # Run the real wave5b test (which makes commits and worktrees) from the worktree with the hook's env.
    test_file = ROOT / "tests" / "test_signals_telemetry_review_wave5b.py"
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(test_file), "-q", "-k", "provenance_and_content", "-p", "no:cacheprovider"],
        cwd=wt, env=child,
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert snapshot() == before


def test_resolve_base_without_base_picks_the_branch_it_was_cut_from(tmp_path):
    # the pre-push hook passes no --base: a branch cut from staging must compare against origin/staging (where its
    # pass cache was recorded), one cut from main against origin/main, a tie against origin/main
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    def git(*a):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                              check=True, capture_output=True, text=True, env=env).stdout.strip()
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=env)
    git("commit", "-q", "--allow-empty", "-m", "m1")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert pre_pr_check.resolve_base(repo)[0] == "origin/main"            # staging missing: main
    git("update-ref", "refs/remotes/origin/staging", "HEAD")
    assert pre_pr_check.resolve_base(repo)[0] == "origin/main"            # tie: main
    git("commit", "-q", "--allow-empty", "-m", "s1")
    git("update-ref", "refs/remotes/origin/staging", "HEAD")
    git("commit", "-q", "--allow-empty", "-m", "feature")
    ref, mb = pre_pr_check.resolve_base(repo)
    assert ref == "origin/staging" and mb == git("rev-parse", "origin/staging")
    assert pre_pr_check.resolve_base(repo, "origin/main")[0] == "origin/main"   # an explicit --base wins


# --- Focused checks: requested coverage is resolved before any receipt is trusted -----------------------------


def _run_check(local: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "scripts/pre_pr_check.py", *args],
        cwd=local,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _evidence(local: pathlib.Path, *extra: str) -> dict:
    proc = _run_check(local, "--list", "--json", *extra)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    doc = json.loads(proc.stdout)
    assert pre_pr_check.validate_evidence(doc) == []
    return doc


def _paths(items: list[dict]) -> list[str]:
    return [i["path"] for i in items]


def _commit_change(local: pathlib.Path, rel: str, text: str, message: str) -> None:
    target = local / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(local, "add", rel)
    _git(local, "commit", "-m", message)


def _requested(local: pathlib.Path, tests: list[str], *, full: bool = False):
    return pre_pr_check.build_requested(local, unit_tests=tests, browser_tests=[], full=full, full_browser=False)


def _key(local: pathlib.Path) -> dict[str, str]:
    _head, tree = pre_pr_check.head_shas(local)
    base = _git(local, "merge-base", "HEAD", "origin/main").stdout.strip()
    return pre_pr_check.coverage_key(local, tree_sha=tree, base_sha=base, mypy_version=pre_pr_check.pinned_mypy_version(local))


def _receipt(local: pathlib.Path, covered_tests: list[str], *, full: bool = False) -> dict:
    head, _tree = pre_pr_check.head_shas(local)
    pre_pr_check.write_pass_cache(
        local,
        key=_key(local),
        head_sha=head,
        covered=_requested(local, covered_tests, full=full),
        observations={},
        prior_failed_attempts=[],
    )
    return json.loads(pre_pr_check.pass_cache_path(local).read_text(encoding="utf-8"))


def test_cache_zero_file_receipt_never_covers_the_full_suite(tmp_path: pathlib.Path) -> None:
    """A receipt that covered none of the unit files used to print "Pass cache hit" before --full was looked at."""
    _origin, local = _setup_mini_repo(tmp_path)
    _git(local, "checkout", "-b", "feat/zero-file")
    _commit_change(local, "app.py", "def compute_total(value: int) -> int:\n    return value + 1\n", "edit")
    head, tree = pre_pr_check.head_shas(local)
    base = _git(local, "merge-base", "HEAD", "origin/main").stdout.strip()
    cache = pre_pr_check.pass_cache_path(local)

    # The legacy receipt shape the old gate trusted: right tree, base and mypy, zero tests.
    cache.write_text(json.dumps({
        "tree_sha": tree, "head_sha": head, "base_sha": base,
        "mypy_version": pre_pr_check.pinned_mypy_version(local), "tests": [], "browser": False, "browser_tests": [],
    }), encoding="utf-8")
    legacy = _run_check(local, "--full", "--cached")
    assert "Pass cache hit" not in legacy.stdout, legacy.stdout
    assert "legacy receipts prove no coverage" in legacy.stdout
    assert "tests/test_unrelated.py" in legacy.stdout, "the full suite must actually run"

    # The current shape with an honest zero-file receipt for the same tree.
    _receipt(local, [])
    zero = _run_check(local, "--full", "--cached")
    assert "Pass cache hit" not in zero.stdout, zero.stdout
    assert zero.returncode == 0, zero.stdout + zero.stderr
    assert "full unit coverage requested; the receipt covers 0 of 3 test file(s)" in zero.stdout
    assert json.loads(cache.read_text(encoding="utf-8"))["covered"]["full_unit"] is True


def test_uncovered_code_change_fails_with_or_without_a_zero_test_receipt(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    _commit_change(local, "uncovered.py", "ANSWER = 42\n", "add code without tests")

    before_cache = _run_check(local)
    assert before_cache.returncode == 1, before_cache.stdout + before_cache.stderr
    assert not pre_pr_check.pass_cache_path(local).exists()

    _receipt(local, [])
    for mode in [(), ("--light",), ("--light", "--touched")]:
        run = _run_check(local, "--cached", *mode)
        assert run.returncode == 1, run.stdout + run.stderr
        assert "No unit test files selected for changed code" in run.stderr
        assert "Pass cache hit" not in run.stdout
        doc = json.loads(pre_pr_check.evidence_path(local).read_text(encoding="utf-8"))
        assert doc["result"] == "failed"
        assert doc["selected_tests"] == []


def test_touched_check_runs_an_affected_test_when_no_test_was_edited(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    app = local / "app.py"
    _commit_change(local, "app.py", app.read_text(encoding="utf-8").replace("value + 1", "value + 99"), "break calculation")

    run = _run_check(local, "--light", "--touched")
    assert run.returncode == 1, run.stdout + run.stderr
    assert "FAILED tests/test_app.py::test_compute_total" in run.stdout


def test_cache_reuses_identical_focused_run_and_partial_never_authorizes_full(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    _git(local, "checkout", "-b", "feat/focused")
    _commit_change(local, "app.py", "def compute_total(value: int) -> int:\n    return value + 1\n\n\ndef extra() -> int:\n    return 3\n", "edit")

    first = _run_check(local)
    assert first.returncode == 0, first.stdout + first.stderr
    receipt = json.loads(pre_pr_check.pass_cache_path(local).read_text(encoding="utf-8"))
    assert receipt["covered"]["full_unit"] is False
    assert "tests/test_app.py" in receipt["covered"]["unit"]
    assert "tests/test_unrelated.py" not in receipt["covered"]["unit"]

    again = _run_check(local, "--cached")
    assert "Pass cache hit" in again.stdout and "covers every requested test" in again.stdout, again.stdout
    assert "==>" not in again.stdout, "an identical focused run must not run anything again"

    full = _run_check(local, "--full", "--cached")
    assert "Pass cache hit" not in full.stdout, full.stdout
    assert "full unit coverage requested" in full.stdout
    assert "tests/test_unrelated.py" in full.stdout
    # Only the run that really was full may now vouch for full coverage, and it vouches for the focused one too.
    assert json.loads(pre_pr_check.pass_cache_path(local).read_text(encoding="utf-8"))["covered"]["full_unit"] is True
    assert "Pass cache hit" in _run_check(local, "--cached").stdout


def test_cache_goes_stale_when_base_dependencies_selector_workflow_or_a_selected_test_changes(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    _git(local, "checkout", "-b", "feat/stale")
    _commit_change(local, "app.py", "def compute_total(value: int) -> int:\n    return value + 1\n", "edit")
    receipt = _receipt(local, ["tests/test_app.py"])
    key = _key(local)
    want = _requested(local, ["tests/test_app.py"])
    assert pre_pr_check.evaluate_receipt(receipt, key=key, requested=want) == (True, "receipt covers every requested test")

    for field in pre_pr_check.KEY_FIELDS:
        ok, why = pre_pr_check.evaluate_receipt(receipt, key={**key, field: key[field] + "-changed"}, requested=want)
        assert not ok and f"stale proof: {field} changed" in why, (field, why)

    # A selected test whose content changed is not covered, even when everything else matches.
    edited = pre_pr_check.Requested(unit={"tests/test_app.py": "0" * 40}, browser={}, full=False, full_browser=False)
    ok, why = pre_pr_check.evaluate_receipt(receipt, key=key, requested=edited)
    assert not ok and "missing or changed: tests/test_app.py" in why

    # A newly selected test is not covered either.
    wider = _requested(local, ["tests/test_app.py", "tests/test_unrelated.py"])
    ok, why = pre_pr_check.evaluate_receipt(receipt, key=key, requested=wider)
    assert not ok and "covers 1 of 2 requested unit test file(s)" in why

    # Real base change: main moves, the branch is rebased, and the old proof is refused by the CLI.
    _run_check(local)
    _git(local, "checkout", "main")
    _commit_change(local, "NOTES.md", "main moved\n", "main moves on")
    _git(local, "push", "origin", "main")
    _git(local, "checkout", "feat/stale")
    _git(local, "rebase", "main")
    after = _run_check(local, "--cached")
    assert "Pass cache hit" not in after.stdout, after.stdout


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"complete": False}, "incomplete"),
        ({"cancelled": True}, "cancelled"),
        ({"skipped_required": ["tests/browser/test_ui.py::test_x"]}, "skipped required"),
        ({"result": "failed"}, "not passed"),
        ({"scope": "remote"}, "not a local run"),
        ({"schema": 1}, "legacy receipts"),
    ],
)
def test_cache_rejects_incomplete_cancelled_skipped_and_foreign_receipts(
    tmp_path: pathlib.Path, change: dict, expected: str
) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    receipt = {**_receipt(local, ["tests/test_app.py"]), **change}
    ok, why = pre_pr_check.evaluate_receipt(receipt, key=_key(local), requested=_requested(local, ["tests/test_app.py"]))
    assert not ok and expected in why, why


def test_cache_local_pass_never_satisfies_a_remote_gate(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    receipt = _receipt(local, ["tests/test_app.py"])
    ok, why = pre_pr_check.evaluate_receipt(
        receipt, key=_key(local), requested=_requested(local, ["tests/test_app.py"]), gate="remote"
    )
    assert not ok and "cannot satisfy a remote gate" in why
    _git(local, "checkout", "-b", "feat/remote")
    _commit_change(local, "app.py", "def compute_total(value: int) -> int:\n    return value + 1\n", "edit")
    proc = _run_check(local, "--gate", "remote", "--cached")
    assert proc.returncode == 1 and "cannot satisfy a remote gate" in proc.stderr
    assert json.loads(pre_pr_check.evidence_path(local).read_text(encoding="utf-8"))["result"] == "rejected"


def test_discovery_evidence_explains_narrow_edit_shared_dependency_and_new_test(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    _commit_change(local, "shared.py", "def helper() -> int:\n    return 1\n", "add shared")
    _commit_change(local, "app.py", "import shared\n\n\ndef compute_total(value: int) -> int:\n    return value + shared.helper()\n\n\ndef handle_route(path: str) -> str:\n    return path\n", "use shared")
    _commit_change(local, "tests/test_shared_user.py", "import shared\n\n\ndef test_shared() -> None:\n    assert shared.helper() == 1\n", "test shared")
    _git(local, "push", "origin", "main")

    _git(local, "checkout", "-b", "feat/narrow")
    _commit_change(local, "app.py", "import shared\n\n\ndef compute_total(value: int) -> int:\n    return value + shared.helper() + 0\n\n\ndef handle_route(path: str) -> str:\n    return path\n", "narrow")
    narrow = _evidence(local)
    assert "tests/test_app.py" in _paths(narrow["selected_tests"])
    assert "tests/test_unrelated.py" not in _paths(narrow["selected_tests"])
    assert all(item["why"] for item in narrow["selected_tests"])

    _git(local, "checkout", "-b", "feat/shared", "main")
    _commit_change(local, "shared.py", "def helper() -> int:\n    return 2\n", "shared edit")
    shared = _evidence(local)
    assert {"tests/test_app.py", "tests/test_shared_user.py"} <= set(_paths(shared["selected_tests"]))
    via = {i["path"]: " ".join(i["why"]) for i in shared["selected_tests"]}
    assert "shared" in via["tests/test_shared_user.py"] and "shared" in via["tests/test_app.py"]

    _git(local, "checkout", "-b", "feat/new-test", "main")
    _commit_change(local, "tests/test_brand_new.py", "def test_brand_new() -> None:\n    assert True\n", "new test")
    fresh = _evidence(local)
    assert _paths(fresh["selected_tests"]) == ["tests/test_brand_new.py"]


def test_discovery_evidence_flags_unclear_dependencies_with_a_bounded_domain_check(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    _commit_change(local, "widget_tools.py", "def tool() -> int:\n    return 1\n", "add widget tool")
    _git(local, "push", "origin", "main")
    _git(local, "checkout", "-b", "feat/domain")
    _commit_change(local, "widget_tools.py", "def tool() -> int:\n    return 2\n", "edit widget tool")
    doc = _evidence(local)
    assert "tests/test_widget_caller.py" in _paths(doc["selected_tests"])
    why = next(i["why"] for i in doc["selected_tests"] if i["path"] == "tests/test_widget_caller.py")
    assert any("bounded domain check" in w for w in why)
    assert any("unclear dependencies for widget_tools.py" in r for r in doc["deferred_risks"])

    _git(local, "checkout", "-b", "feat/windows", "main")
    _commit_change(local, "board/runners/cloud_runner.py", "X = 1\n", "runner")
    windows = _evidence(local)
    flagged = any("Windows-specific files changed" in r for r in windows["deferred_risks"])
    assert flagged is (os.name != "nt")


def test_discovery_docs_only_edit_validates_links_and_runs_no_tests(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    _commit_change(local, "docs/existing.md", "# Existing\n", "doc")
    _git(local, "push", "origin", "main")
    _git(local, "checkout", "-b", "feat/docs")
    _commit_change(local, "docs/new.md", "[ok](existing.md) [web](https://example.invalid/x) [anchor](#top)\n```\n[code](nowhere.md)\n```\n", "good doc")
    good = _evidence(local)
    assert good["docs_only"] is True and good["selected_tests"] == [] and good["docs_problems"] == []
    run = _run_check(local)
    assert run.returncode == 0, run.stdout + run.stderr

    _commit_change(local, "docs/bad.md", "[gone](missing.md)\n", "bad doc")
    bad = _run_check(local)
    assert bad.returncode == 1
    assert "docs/bad.md: broken link missing.md" in bad.stderr
    assert "==>" not in bad.stdout, "nothing may run once the docs fail"


def test_browser_selection_names_the_reason_for_every_browser_test(tmp_path: pathlib.Path) -> None:
    _origin, local = _setup_mini_repo(tmp_path)
    _commit_change(local, "tests/browser/test_ui.py", "def test_ui() -> None:\n    assert True\n", "browser test")
    _commit_change(local, "static/app.js", "const x = 1;\n", "asset")
    _git(local, "push", "origin", "main")
    _git(local, "checkout", "-b", "feat/ui")
    _commit_change(local, "static/app.js", "const x = 2;\n", "asset edit")
    doc = _evidence(local)
    assert _paths(doc["browser_tests"]) == ["tests/browser/test_ui.py"]
    assert "static/ assets changed: static/app.js" in doc["browser_tests"][0]["why"][0]
    human = _run_check(local, "--list")
    assert "Browser tests (1): UI/browser contract changed: static/ assets changed" in human.stdout


def test_cache_first_run_failure_and_warning_survive_a_passing_rerun(tmp_path: pathlib.Path) -> None:
    """A rerun that passes explains neither a first-run failure nor a warning: both stay in the evidence."""
    _origin, local = _setup_mini_repo(tmp_path)
    _git(local, "checkout", "-b", "feat/flaky")
    _commit_change(local, "app.py", "def compute_total(value: int) -> int:\n    return value + 1\n", "edit")
    _commit_change(
        local,
        "tests/test_flaky_first_run.py",
        "import pathlib\nimport warnings\n\nimport app\n\n\n"
        "def test_first_run_only() -> None:\n"
        "    assert app.compute_total(1) == 2\n"
        "    marker = pathlib.Path(__file__).resolve().parents[1] / '.git' / 'flake-marker'\n"
        "    warnings.warn('save raced a second writer', UserWarning)\n"
        "    if not marker.exists():\n        marker.write_text('seen')\n        raise AssertionError('first run only')\n",
        "flaky test",
    )
    first = _run_check(local)
    assert first.returncode != 0
    assert not pre_pr_check.pass_cache_path(local).exists()
    failures = json.loads(pre_pr_check.failure_record_path(local).read_text(encoding="utf-8"))
    assert failures["attempts"][0]["failed"] == ["tests/test_flaky_first_run.py::test_first_run_only"]
    assert json.loads(pre_pr_check.evidence_path(local).read_text(encoding="utf-8"))["result"] == "failed"

    second = _run_check(local)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "DEFERRED RISK: an earlier run of this same tree failed in" in second.stdout
    assert "tests/test_flaky_first_run.py::test_first_run_only" in second.stdout
    assert "DEFERRED RISK: 1 pytest warning(s) were raised" in second.stdout
    receipt = json.loads(pre_pr_check.pass_cache_path(local).read_text(encoding="utf-8"))
    assert receipt["prior_failed_attempts"][0]["failed"] == ["tests/test_flaky_first_run.py::test_first_run_only"]
    assert receipt["observations"]["warnings"] == 1


def test_pre_push_hook_and_workflow_publish_the_evidence_without_rerunning_jobs() -> None:
    workflow = (ROOT / ".github" / "workflows" / "checks.yml").read_text(encoding="utf-8")
    assert "scripts/pre_pr_check.py --base HEAD^1 --list" in workflow
    assert "scripts/pre_pr_check.py --base HEAD^1 --check-ui" in workflow
    for job in ("lint:", "ui-gate:", "pydantic-compat:", "tests-ubuntu-shard:", "tests-ubuntu:", "tests-windows:"):
        assert f"\n  {job}" in workflow, f"required job {job} must stay"
    hook = (ROOT / ".githooks" / "pre-push").read_text(encoding="utf-8")
    assert "--from-hook" in hook and "pre-pr-evidence.json" in hook


EXAMPLES = ROOT / "tests" / "fixtures" / "pre-pr-focused-checks"


def test_discovery_published_examples_follow_the_evidence_format_and_decide_as_stated() -> None:
    index = json.loads((EXAMPLES / "examples.json").read_text(encoding="utf-8"))
    assert index["schema"] == pre_pr_check.EVIDENCE_SCHEMA and index["version"] == 1
    assert {e["result"] for e in index["examples"]} == set(pre_pr_check.EVIDENCE_RESULTS)
    checks = {m["legacy"] for m in index["legacy_check_mapping"]}
    assert {"lint", "ui-gate", "pydantic-compat", "tests (ubuntu-latest)", "tests (windows-latest)"} <= checks
    for entry in index["examples"]:
        doc = json.loads((EXAMPLES / entry["file"]).read_text(encoding="utf-8"))
        assert pre_pr_check.validate_evidence(doc) == [], entry["file"]
        assert doc["result"] == entry["result"]
        if "receipt" in entry:
            receipt = json.loads((EXAMPLES / entry["receipt"]).read_text(encoding="utf-8"))
            requested = pre_pr_check.Requested(
                unit={t["path"]: t["blob"] for t in doc["selected_tests"]},
                browser={t["path"]: t["blob"] for t in doc["browser_tests"]},
                full=doc["full"],
                full_browser=False,
            )
            ok, why = pre_pr_check.evaluate_receipt(receipt, key=doc["key"], requested=requested)
            assert ok is entry["receipt_accepted"], (entry["file"], why)
            if not ok:
                assert entry["rejection_contains"] in why


def test_light_selection_keeps_users_of_a_changed_helper_and_names_what_it_leaves(tmp_path: pathlib.Path) -> None:
    """A broken shared helper must fail the light run, and what light leaves to main shows as a deferred risk."""
    _origin, local = _setup_mini_repo(tmp_path)
    _commit_change(local, "tests/support_widgets.py", "def make_widget() -> str:\n    return 'w'\n", "helper")
    _commit_change(local, "tests/test_uses_helper.py",
                   "from support_widgets import make_widget\n\n\ndef test_widget() -> None:\n    assert make_widget() == 'w'\n",
                   "helper user")
    _commit_change(local, "settings.yml", "level: 1\n", "settings")
    _commit_change(local, "tests/test_settings_file.py",
                   "import pathlib\n\n\ndef test_settings_file() -> None:\n    assert pathlib.Path('settings.yml').name\n",
                   "settings mention")
    _git(local, "push", "origin", "main")

    _git(local, "checkout", "-b", "feat/helper")
    _commit_change(local, "tests/support_widgets.py", "def make_widget() -> str:\n    return 'w2'\n", "helper edit")
    wide = _paths(_evidence(local)["selected_tests"])
    light = _evidence(local, "--light")
    assert "tests/test_uses_helper.py" in wide
    assert "tests/test_uses_helper.py" in _paths(light["selected_tests"])

    _git(local, "checkout", "-b", "feat/settings", "main")
    _commit_change(local, "settings.yml", "level: 2\n", "settings edit")
    wide = _paths(_evidence(local)["selected_tests"])
    light = _evidence(local, "--light")
    left = [t for t in wide if t not in _paths(light["selected_tests"])]
    assert left, (wide, light["selected_tests"])
    assert any(r.startswith("light run: ") and left[0] in r for r in light["deferred_risks"]), light["deferred_risks"]


def test_light_list_json_prints_only_json_on_stdout(tmp_path: pathlib.Path) -> None:
    """The affected-tests job parses `--light --list --json` output: the light-run note goes to stderr."""
    # Exercise a real parent diff without tying this output contract to the size of the current PR.
    _, local = _setup_mini_repo(tmp_path)
    _commit_change(local, "tests/test_app.py", "def test_sum():\n    assert 1 + 1 == 2\n", "change one test")
    out = subprocess.run([sys.executable, "-I", str(local / "scripts" / "pre_pr_check.py"), "--light", "--list", "--json",
                          "--base", "HEAD^1"],
                         cwd=str(local), capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    json.loads(out.stdout)


def test_browser_gate_accepts_the_chromium_the_browser_tests_launch(tmp_path: pathlib.Path, monkeypatch) -> None:
    """tests/browser launch BOARD_CHROMIUM when set; the gate takes that same browser, and only a real executable."""
    browser = tmp_path / "chrome"
    browser.write_text("#!/bin/sh\n", encoding="utf-8")
    browser.chmod(0o755)
    monkeypatch.setenv("BOARD_CHROMIUM", str(browser))
    if os.name != "nt":
        assert pre_pr_check.playwright_chromium_available() is True
        browser.chmod(0o644)
        assert pre_pr_check.playwright_chromium_available() is False
    monkeypatch.setenv("BOARD_CHROMIUM", str(tmp_path / "missing-chrome"))
    assert pre_pr_check.playwright_chromium_available() is False
    monkeypatch.setenv("BOARD_CHROMIUM", str(tmp_path))
    assert pre_pr_check.playwright_chromium_available() is False

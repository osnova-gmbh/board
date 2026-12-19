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


def test_base_is_the_closer_of_staging_and_main_in_a_real_repo(tmp_path: pathlib.Path) -> None:
    """The pre-push hook passes no --base: a branch built on staging compares against staging, one built on main
    against main, so neither sees the other branch's commits as its own change."""
    _origin, local = _setup_mini_repo(tmp_path)
    _git(local, "checkout", "-b", "staging")
    for n in range(3):                                  # staging is ahead of main
        (local / f"staging_{n}.py").write_text(f"VALUE = {n}\n", encoding="utf-8")
        _git(local, "add", ".")
        _git(local, "commit", "-m", f"staging work {n}")
    _git(local, "push", "-u", "origin", "staging")
    _git(local, "checkout", "-b", "feat/on-staging")
    (local / "app.py").write_text("def compute_total(value: int) -> int:\n    return value + 2\n", encoding="utf-8")
    _git(local, "commit", "-am", "work on staging")
    staging_tip = _git(local, "rev-parse", "origin/staging").stdout.strip()
    assert pre_pr_check.resolve_base(local) == ("origin/staging", staging_tip)
    assert pre_pr_check.resolve_base(local, "origin/main")[0] == "origin/main"     # an explicit base still wins

    _git(local, "checkout", "-b", "feat/on-main", "origin/main")
    (local / "app.py").write_text("def compute_total(value: int) -> int:\n    return value + 3\n", encoding="utf-8")
    _git(local, "commit", "-am", "work on main")
    main_tip = _git(local, "rev-parse", "origin/main").stdout.strip()
    assert pre_pr_check.resolve_base(local) == ("origin/main", main_tip)

    _git(local, "checkout", "-b", "feat/at-both", "origin/main")    # equally close to both: main is preferred
    _git(local, "push", "origin", "origin/main:refs/heads/staging", "--force")
    _git(local, "fetch", "origin")
    (local / "other.py").write_text("X = 1\n", encoding="utf-8")
    _git(local, "add", ".")
    _git(local, "commit", "-m", "work at both")
    assert pre_pr_check.resolve_base(local) == ("origin/main", main_tip)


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
        "diff --git a/policy_hook.py b/policy_hook.py\n"
        "--- a/policy_hook.py\n"
        "+++ b/policy_hook.py\n"
        "@@ -20,1 +20,1 @@\n-old\n+new\n"
    )
    res_non_ui = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["policy_hook.py"], diff=non_ui_diff)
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

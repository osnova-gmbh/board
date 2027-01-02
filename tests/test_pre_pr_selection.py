"""Real integration tests for tightened scripts/pre_pr_check.py selection, caching, and recall."""
from __future__ import annotations

import ast
import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
_DATA = tempfile.TemporaryDirectory(prefix="board-pre-pr-selection-test-")
os.environ["BOARD_DATA"] = _DATA.name
sys.path.insert(0, str(ROOT))
for _name in list(sys.modules):
    if _name == "board" or _name.startswith("board."):
        del sys.modules[_name]

from board import config

_SPEC = importlib.util.spec_from_file_location("board_pre_pr_selection_mod", ROOT / "scripts" / "pre_pr_check.py")
assert _SPEC and _SPEC.loader
pre_pr_check = importlib.util.module_from_spec(_SPEC)
sys.modules["board_pre_pr_selection_mod"] = pre_pr_check
_SPEC.loader.exec_module(pre_pr_check)


@pytest.fixture(scope="module", autouse=True)
def _cleanup_board_data():
    try:
        yield
    finally:
        _DATA.cleanup()


def _git(cwd: pathlib.Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return subprocess.run(
        ["git", *config.GIT_SAFE, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _setup_board_like_repo(tmp_path: pathlib.Path) -> pathlib.Path:
    """Create a real git repo mimicking Board's high-fan-out modules, UI routes, static assets, docs, and tests."""
    origin = tmp_path / "origin.git"
    local = tmp_path / "repo"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", str(origin), str(local))
    _git(local, "checkout", "-b", "main")

    (local / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "pre_pr_check.py", local / "scripts" / "pre_pr_check.py")
    (local / "pyproject.toml").write_text(
        '[tool.mypy]\npython_version = "3.11"\nfiles = ["board", "server.py"]\ncheck_untyped_defs = true\n',
        encoding="utf-8",
    )
    (local / ".gitignore").write_text(".mypy_cache/\n__pycache__/\n", encoding="utf-8")
    (local / "README.md").write_text("# Mini Board\n\nOverview.\n", encoding="utf-8")
    (local / "docs").mkdir()
    (local / "docs" / "guide.md").write_text("# Guide\n\nSome prose.\n", encoding="utf-8")

    (local / "board" / "engines").mkdir(parents=True)
    (local / "board" / "__init__.py").write_text("", encoding="utf-8")
    (local / "board" / "engines" / "__init__.py").write_text("", encoding="utf-8")
    (local / "board" / "config.py").write_text(
        '"""Config module."""\n'
        "DATA = 'default'\n\n\n"
        "def load_boot_flag() -> int:\n"
        "    return 1\n\n\n"
        "BOOT = load_boot_flag()\n\n\n"
        "def isolated_helper_alpha(x: int) -> int:\n"
        "    return x + 2\n\n\n"
        "def pi_command_helper() -> list[str]:\n"
        "    return ['pi', '--run']\n",
        encoding="utf-8",
    )
    (local / "board" / "cloud.py").write_text(
        "def cloud_dispatch() -> str:\n    return 'cloud'\n",
        encoding="utf-8",
    )
    (local / "board" / "engines" / "cloud.py").write_text(
        "def engine_cloud_probe() -> str:\n    return 'engine-cloud'\n",
        encoding="utf-8",
    )
    (local / "board" / "engines" / "pi.py").write_text(
        "from board import config\n\n\n"
        "def pi_argv() -> list[str]:\n"
        "    return config.pi_command_helper()\n",
        encoding="utf-8",
    )
    (local / "board" / "web.py").write_text(
        '"""HTTP handler module."""\n\n\n'
        "def _orch_fast_helper(x: int) -> int:\n"
        "    return x * 2\n\n\n"
        "def warm_stats_helper() -> int:\n"
        "    return 7\n\n\n"
        "class H:\n"
        "    def handle(self, path: str) -> str:\n"
        '        if path == "/api/status":\n'
        '            return "status"\n'
        '        if path == "/api/send":\n'
        "            val = _orch_fast_helper(1)\n"
        '            return f"sent:{val}"\n'
        '        if path == "/api/health":\n'
        '            return "ok"\n'
        '        return "404"\n',
        encoding="utf-8",
    )
    (local / "server.py").write_text(
        "from board import config\n\n\n"
        "def boot_server() -> str:\n"
        "    return config.DATA\n",
        encoding="utf-8",
    )
    (local / "static").mkdir()
    (local / "static" / "board.js").write_text(
        "function renderBoard() {\n  return 'ok';\n}\n",
        encoding="utf-8",
    )
    (local / "static" / "board.css").write_text(
        ".panel { color: #111; }\n",
        encoding="utf-8",
    )
    (local / "static" / "index.html").write_text(
        "<!doctype html><html><body><div class='panel'>Board</div></body></html>\n",
        encoding="utf-8",
    )

    tests_dir = local / "tests"
    tests_dir.mkdir()
    # 12 boilerplate tests importing board.config and referencing dummy "README.md" & local variable `server`.
    for i in range(12):
        (tests_dir / f"test_boilerplate_{i:02d}.py").write_text(
            "import time\n\n"
            "from board import config\n\n\n"
            f"def test_boilerplate_{i:02d}(tmp_path) -> None:\n"
            "    assert config.DATA == 'default'\n"
            "    (tmp_path / 'README.md').write_text('dummy', encoding='utf-8')\n"
            "    server = 'local-var'\n"
            "    time.sleep(0.05)\n"
            "    assert server == 'local-var'\n",
            encoding="utf-8",
        )
    (tests_dir / "test_readme_contract.py").write_text(
        "import pathlib\n\n"
        "ROOT = pathlib.Path(__file__).resolve().parents[1]\n\n\n"
        "def test_readme_heading() -> None:\n"
        '    assert "# Mini Board" in (ROOT / "README.md").read_text(encoding="utf-8")\n',
        encoding="utf-8",
    )
    (tests_dir / "test_pi_caller.py").write_text(
        "from board.engines import pi\n\n\n"
        "def test_pi_argv() -> None:\n"
        "    assert pi.pi_argv() == ['pi', '--run']\n",
        encoding="utf-8",
    )
    (tests_dir / "test_alpha_helper.py").write_text(
        "from board import config\n\n\n"
        "def test_isolated_helper_alpha() -> None:\n"
        "    assert config.isolated_helper_alpha(3) == 5\n",
        encoding="utf-8",
    )
    (tests_dir / "test_cloud_only.py").write_text(
        "import pathlib\n\n"
        "from board import cloud\n\n"
        "ROOT = pathlib.Path(__file__).resolve().parents[1]\n\n\n"
        "def test_cloud_dispatch() -> None:\n"
        "    assert cloud.cloud_dispatch() == 'cloud'\n"
        '    assert "cloud_dispatch" in (ROOT / "board" / "cloud.py").read_text(encoding="utf-8")\n',
        encoding="utf-8",
    )
    (tests_dir / "test_send_route.py").write_text(
        "from board import web\n\n\n"
        "def test_api_send() -> None:\n"
        '    assert web.H().handle("/api/send") == "sent:2"\n',
        encoding="utf-8",
    )
    (tests_dir / "test_health_route.py").write_text(
        "from board import web\n\n\n"
        "def test_api_health() -> None:\n"
        '    assert web.H().handle("/api/health") == "ok"\n',
        encoding="utf-8",
    )
    (tests_dir / "test_static_assets.py").write_text(
        "import pathlib\n\n"
        "ROOT = pathlib.Path(__file__).resolve().parents[1]\n\n\n"
        "def test_board_js_present() -> None:\n"
        '    assert "renderBoard" in (ROOT / "static" / "board.js").read_text(encoding="utf-8")\n',
        encoding="utf-8",
    )
    (tests_dir / "test_signals_telemetry_review_wave5b.py").write_text(
        "import time\nimport unittest\n\n\n"
        "class Wave5bStub(unittest.TestCase):\n"
        "    def test_strict_gate(self) -> None:\n"
        "        time.sleep(0.25)\n"
        "        self.assertTrue(True)\n\n\n"
        'if __name__ == "__main__":\n'
        "    unittest.main()\n",
        encoding="utf-8",
    )
    browser_dir = tests_dir / "browser"
    browser_dir.mkdir()
    (browser_dir / "conftest.py").write_text("# browser fixture\n", encoding="utf-8")
    (browser_dir / "test_browser_a.py").write_text("def test_a() -> None:\n    assert True\n", encoding="utf-8")
    (browser_dir / "test_browser_b.py").write_text("def test_b() -> None:\n    assert True\n", encoding="utf-8")

    _git(local, "add", ".")
    _git(local, "commit", "-m", "initial")
    _git(local, "push", "-u", "origin", "main")
    return local


def _run_check(repo: pathlib.Path, *extra_args: str) -> tuple[subprocess.CompletedProcess[str], float]:
    env = dict(os.environ)
    env.pop("BOARD_PRE_PR_ROOT", None)
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-I", "scripts/pre_pr_check.py", *extra_args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc, time.monotonic() - t0


def _reset_repo(repo: pathlib.Path) -> None:
    _git(repo, "checkout", "--", ".")
    _git(repo, "clean", "-fd", "-e", ".mypy_cache")


def test_tightened_selection_cuts_benign_test_counts_and_wall_clock(tmp_path: pathlib.Path) -> None:
    """Real end-to-end integration test comparing before (--full / unfiltered) vs tightened selection counts and wall-clock."""
    repo = _setup_board_like_repo(tmp_path)
    merge_base = _git(repo, "rev-parse", "origin/main").stdout.strip()

    # Confirm a warm run reuses the separate mypy caches without thrashing, and that the cold run leaves the tree
    # clean. Cold and warm wall-clock are noisy on a busy PC, so measure a cache-cleared cold run and the warm run
    # right after it, up to three times, and take the fastest of each side under the same load: a genuinely reused
    # cache still wins, while one unlucky sample (a slow warm, or a lucky quick cold) can no longer decide it.
    cold_dt: float | None = None
    warm_dt: float | None = None
    for _ in range(3):
        shutil.rmtree(repo / ".mypy_cache", ignore_errors=True)
        cold_proc, one_cold = _run_check(repo)
        assert cold_proc.returncode == 0, cold_proc.stdout + cold_proc.stderr
        assert (repo / ".mypy_cache" / "native").is_dir()
        assert (repo / ".mypy_cache" / "win32").is_dir()
        cold_dt = one_cold if cold_dt is None else min(cold_dt, one_cold)
        warm_proc, one_warm = _run_check(repo)
        assert warm_proc.returncode == 0, warm_proc.stdout + warm_proc.stderr
        warm_dt = one_warm if warm_dt is None else min(warm_dt, one_warm)
        if warm_dt < cold_dt:
            break
    assert pre_pr_check.working_tree_clean(repo)
    assert cold_dt is not None and warm_dt is not None
    assert warm_dt < cold_dt, f"Expected warm separate mypy caches ({warm_dt:.2f}s) faster than cold ({cold_dt:.2f}s)"

    # T952 cache artifacts (.coverage, test-results/, playwright-report/, *.pyc) must keep tree clean and hit --cached.
    for rel, body in (
        (".coverage", "probe coverage artifact\n"),
        ("test-results/manifest.json", "{}\n"),
        ("playwright-report/index.html", "<!-- report -->\n"),
        ("probe.pyc", "bytecode\n"),
    ):
        artifact = repo / rel
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text(body, encoding="utf-8")
        assert pre_pr_check.working_tree_clean(repo), f"{rel} should not dirty working tree"
        disc_cache = pre_pr_check.discover_affected_tests(repo, merge_base)
        assert disc_cache.test_files == [], f"{rel} should select 0 unit tests"
        assert disc_cache.browser_tests == [], f"{rel} should select 0 browser tests"
        cached_proc, cached_dt = _run_check(repo, "--cached")
        assert cached_proc.returncode == 0, cached_proc.stdout + cached_proc.stderr
        assert "Pass cache hit" in cached_proc.stdout
        assert cached_dt < cold_dt, f"--cached with {rel} ({cached_dt:.2f}s) should beat cold ({cold_dt:.2f}s)"
        _reset_repo(repo)

    # Measure unfiltered (--full) baseline wall-clock for comparison.
    full_proc, full_dt = _run_check(repo, "--full")
    assert full_proc.returncode == 0, full_proc.stdout + full_proc.stderr
    all_unit_count = len(pre_pr_check.all_unit_test_files(repo))
    assert all_unit_count == 20

    # 1. Docs-only edit: 0 tests selected, 0 static checks, drastically faster wall-clock.
    _reset_repo(repo)
    (repo / "docs" / "guide.md").write_text("# Guide\n\nUpdated prose.\n", encoding="utf-8")
    disc_doc = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert disc_doc.test_files == []
    assert disc_doc.browser_tests == []
    assert pre_pr_check.select_static_checks(repo, "origin/main", "2.5.0", discovery=disc_doc) == []
    doc_proc, doc_dt = _run_check(repo)
    assert doc_proc.returncode == 0, doc_proc.stdout + doc_proc.stderr
    assert doc_dt < full_dt * 0.5, f"Docs-only run ({doc_dt:.2f}s) should be much faster than unfiltered ({full_dt:.2f}s)"

    # 2. README.md edit: selects ONLY repo-anchored contract test (1 vs 13 dummy fixtures) and skips mypy/wave5b.
    _reset_repo(repo)
    (repo / "README.md").write_text("# Mini Board\n\nUpdated overview.\n", encoding="utf-8")
    disc_readme = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert disc_readme.test_files == ["tests/test_readme_contract.py"]
    assert pre_pr_check.select_static_checks(repo, "origin/main", "2.5.0", discovery=disc_readme) == []
    readme_proc, readme_dt = _run_check(repo)
    assert readme_proc.returncode == 0, readme_proc.stdout + readme_proc.stderr
    assert readme_dt < full_dt, f"README run ({readme_dt:.2f}s) should beat unfiltered ({full_dt:.2f}s)"

    # 3. Comment-only edit inside /api/send in board/web.py: 0 unit tests, 0 browser tests, 0 routes.
    _reset_repo(repo)
    web_src = (repo / "board" / "web.py").read_text(encoding="utf-8")
    (repo / "board" / "web.py").write_text(
        web_src.replace('        if path == "/api/send":\n', '        if path == "/api/send":\n            # harmless note\n'),
        encoding="utf-8",
    )
    disc_comment = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert disc_comment.test_files == []
    assert disc_comment.browser_tests == []
    assert disc_comment.ui_changed is False
    assert disc_comment.routes == []
    comment_proc, comment_dt = _run_check(repo)
    assert comment_proc.returncode == 0, comment_proc.stdout + comment_proc.stderr
    assert comment_dt < full_dt

    # 4. Comment-only edits in static/board.js, board.css, index.html: 0 unit tests, ui_changed=False.
    _reset_repo(repo)
    (repo / "static" / "board.js").write_text("function renderBoard() {\n  // note\n  return 'ok';\n}\n", encoding="utf-8")
    (repo / "static" / "board.css").write_text("/* note */\n.panel { color: #111; }\n", encoding="utf-8")
    (repo / "static" / "index.html").write_text(
        "<!doctype html><!-- note --><html><body><div class='panel'>Board</div></body></html>\n",
        encoding="utf-8",
    )
    disc_static_comment = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert disc_static_comment.test_files == []
    assert disc_static_comment.browser_tests == []
    assert disc_static_comment.ui_changed is False

    # 5. Isolated helper edit in high-fan-out board/config.py (13+ importers): selects ONLY real caller test (1 vs 13).
    _reset_repo(repo)
    cfg_src = (repo / "board" / "config.py").read_text(encoding="utf-8")
    (repo / "board" / "config.py").write_text(
        cfg_src.replace("return x + 2", "return x + 2 + 0"),
        encoding="utf-8",
    )
    disc_helper = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert disc_helper.test_files == ["tests/test_alpha_helper.py"]
    helper_proc, helper_dt = _run_check(repo)
    assert helper_proc.returncode == 0, helper_proc.stdout + helper_proc.stderr
    assert len(disc_helper.test_files) < all_unit_count
    assert helper_dt < full_dt * 1.5, f"Helper run ({helper_dt:.2f}s) far exceeded unfiltered ({full_dt:.2f}s)"

    # 6. Isolated helper edit in board/config.py called by board/engines/pi.py: selects pi caller, skips 12 boilerplate tests.
    _reset_repo(repo)
    (repo / "board" / "config.py").write_text(
        cfg_src.replace("return ['pi', '--run']", "return ['pi', '--run'] + []"),
        encoding="utf-8",
    )
    disc_pi = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert disc_pi.test_files == ["tests/test_pi_caller.py"]

    # 7. Isolated unused helper added to board/web.py: 0 unrelated unit tests, ui_changed=False, 0 browser tests.
    _reset_repo(repo)
    (repo / "board" / "web.py").write_text(
        web_src + "\n\ndef _unused_web_helper(n: int) -> int:\n    return n + 1\n",
        encoding="utf-8",
    )
    disc_web_helper = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert disc_web_helper.test_files == []
    assert disc_web_helper.browser_tests == []
    assert disc_web_helper.ui_changed is False

    # 8. Ambiguous filename collision: editing board/engines/cloud.py does NOT select board/cloud.py's test.
    _reset_repo(repo)
    (repo / "board" / "engines" / "cloud.py").write_text(
        "def engine_cloud_probe() -> str:\n    return 'engine-cloud-v2'\n",
        encoding="utf-8",
    )
    disc_cloud = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert "tests/test_cloud_only.py" not in disc_cloud.test_files

    # 9. Bare module name collision: editing server.py does NOT match 12 tests with local variable `server`.
    _reset_repo(repo)
    (repo / "server.py").write_text(
        "from board import config\n\n\n"
        "def boot_server() -> str:\n"
        "    return config.DATA + ''\n",
        encoding="utf-8",
    )
    disc_server = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert len(disc_server.test_files) == 0

    # 10. Real UI/route recall preserved: editing /api/send selects ONLY /api/send (no sibling leak) + UI browser tests.
    _reset_repo(repo)
    (repo / "board" / "web.py").write_text(
        web_src.replace('return f"sent:{val}"', 'return f"sent:{val}" + ""'),
        encoding="utf-8",
    )
    disc_send = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert disc_send.routes == ["/api/send"]
    assert "tests/test_send_route.py" in disc_send.test_files
    assert disc_send.ui_changed is True
    assert set(disc_send.browser_tests) == {"tests/browser/test_browser_a.py", "tests/browser/test_browser_b.py"}

    # 11. Helper called by H (_orch_fast_helper) propagates to H -> full UI + route recall.
    _reset_repo(repo)
    (repo / "board" / "web.py").write_text(
        web_src.replace("return x * 2", "return x * 2 + 0"),
        encoding="utf-8",
    )
    disc_orch = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert disc_orch.ui_changed is True
    assert "tests/test_send_route.py" in disc_orch.test_files
    assert set(disc_orch.browser_tests) == {"tests/browser/test_browser_a.py", "tests/browser/test_browser_b.py"}

    # 12. Module-level dependency (load_boot_flag called at import time) propagates to all board.config importers.
    _reset_repo(repo)
    (repo / "board" / "config.py").write_text(
        cfg_src.replace("return 1", "return 1 + 0"),
        encoding="utf-8",
    )
    disc_boot = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert len(disc_boot.test_files) >= 12

    # 13. Single browser test edit runs ONLY that browser test; shared conftest runs ALL browser tests.
    _reset_repo(repo)
    (repo / "tests" / "browser" / "test_browser_a.py").write_text("def test_a() -> None:\n    assert 1 == 1\n", encoding="utf-8")
    disc_br_one = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert disc_br_one.browser_tests == ["tests/browser/test_browser_a.py"]

    _reset_repo(repo)
    (repo / "tests" / "browser" / "conftest.py").write_text("BROWSER_TIMEOUT = 10\n", encoding="utf-8")
    disc_br_all = pre_pr_check.discover_affected_tests(repo, merge_base)
    assert disc_br_all.ui_changed is True
    assert set(disc_br_all.browser_tests) == {"tests/browser/test_browser_a.py", "tests/browser/test_browser_b.py"}


def test_real_board_repo_before_after_selection_and_recall() -> None:
    """Verify tightened selection eliminates real false positives on the live Board repo while preserving route/UI recall."""
    # 1. Docs-only: README.md selects only real repo-anchored README tests, not dummy fixtures.
    res_readme = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["README.md"], diff="")
    assert "tests/test_review_gate.py" in res_readme.test_files
    assert "tests/test_never_touch.py" in res_readme.test_files
    assert len(res_readme.test_files) <= 4
    assert "tests/test_security.py" not in res_readme.test_files
    assert "tests/test_policy.py" not in res_readme.test_files
    assert pre_pr_check.select_static_checks(ROOT, "origin/main", "2.5.0", discovery=res_readme) == []

    # 2. Docs-only with real contract test: docs/merge-queue.md still selects merge-queue contract test.
    res_mq = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["docs/merge-queue.md"], diff="")
    assert "tests/test_trunk_mergequeue_wave6b.py" in res_mq.test_files
    assert pre_pr_check.select_static_checks(ROOT, "origin/main", "2.5.0", discovery=res_mq) == []

    # 3. AGENTS.md still selects both instruction tests and triggers strict telemetry (wave5b) without mypy/ruff.
    res_agents = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["AGENTS.md"], diff="")
    assert "tests/test_signals_telemetry_review_wave5b.py" in res_agents.test_files
    assert "tests/test_board_skills_marketplace.py" in res_agents.test_files
    agents_steps = [lbl for lbl, _, _ in pre_pr_check.select_static_checks(ROOT, "origin/main", "2.5.0", discovery=res_agents)]
    assert agents_steps == ["strict telemetry (wave5b)"]

    # 4. SKILL.md under board-skills does not match unrelated temp SKILL.md tests.
    res_skill = pre_pr_check.discover_affected_tests(
        ROOT, "HEAD", changed=["board-skills/plugins/board/skills/audit-board/SKILL.md"], diff=""
    )
    assert "tests/test_board_skills_marketplace.py" in res_skill.test_files
    assert "tests/test_skill_loading.py" not in res_skill.test_files

    # 5. server.py / board/skills.py / board/engines/cloud.py do not trigger bare-word or ambiguous filename collisions.
    res_server = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["server.py"], diff="")
    assert "tests/test_plugins_standard_e2e.py" in res_server.test_files
    # The core alias test runs the root launcher directly. Keep the existing limit for all other matches.
    assert "tests/test_core_aliases.py" in res_server.test_files
    assert len(set(res_server.test_files) - {"tests/test_core_aliases.py"}) <= 15
    res_skills = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["board/skills.py"], diff="")
    assert "tests/test_skill_loading.py" in res_skills.test_files
    assert len(res_skills.test_files) <= 5
    res_ecloud = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["board/engines/cloud.py"], diff="")
    assert "tests/test_cloud_threads.py" not in res_ecloud.test_files

    # 6. Comment-only edit inside /api/send in board/core/web.py produces 0 unit tests, 0 browser tests, 0 routes.
    web_lines = (ROOT / "board" / "core" / "web.py").read_text(encoding="utf-8").splitlines()
    send_line = next(i for i, line in enumerate(web_lines, 1) if 'self.path == "/api/send"' in line)
    comment_diff = (
        "diff --git a/board/core/web.py b/board/core/web.py\n"
        "--- a/board/core/web.py\n"
        "+++ b/board/core/web.py\n"
        f"@@ -{send_line + 2},1 +{send_line + 2},2 @@ def _command_result(self):\n"
        "+            # benign comment inside send\n"
    )
    res_web_comment = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["board/core/web.py"], diff=comment_diff)
    assert res_web_comment.test_files == []
    assert res_web_comment.browser_tests == []
    assert res_web_comment.ui_changed is False
    assert res_web_comment.routes == []

    # 7. Real edit inside /api/send in board/core/web.py extracts ONLY /api/send (no sibling route leak) with full recall.
    real_send_diff = (
        "diff --git a/board/core/web.py b/board/core/web.py\n"
        "--- a/board/core/web.py\n"
        "+++ b/board/core/web.py\n"
        f"@@ -{send_line + 2},2 +{send_line + 2},2 @@ def _command_result(self):\n"
        "-            first, was_held = None, False\n"
        "+            first, was_held = None, True\n"
    )
    res_send = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["board/core/web.py"], diff=real_send_diff)
    assert res_send.routes == ["/api/send"]
    assert "tests/test_hold.py" in res_send.test_files
    assert res_send.ui_changed is True
    assert len(res_send.browser_tests) == len(pre_pr_check.all_browser_test_files(ROOT))

    # 8. Real edit inside /api/health in board/core/web.py extracts ONLY /api/health (no leaked /api/stats/* routes).
    health_line = next(i for i, line in enumerate(web_lines, 1) if 'url.path == "/api/health"' in line)
    real_health_diff = (
        "diff --git a/board/core/web.py b/board/core/web.py\n"
        "--- a/board/core/web.py\n"
        "+++ b/board/core/web.py\n"
        f"@@ -{health_line + 1},1 +{health_line + 1},1 @@ def do_GET(self):\n"
        "-            return self._json(200, payload)\n"
        "+            return self._json(200, dict(payload))\n"
    )
    res_health = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["board/core/web.py"], diff=real_health_diff)
    assert res_health.routes == ["/api/health"]
    assert res_health.ui_changed is True

    # 9. _is_distinctive_symbol rejects single capitalized English words while keeping compound/true CamelCase.
    assert pre_pr_check._is_distinctive_symbol("Antigravity") is False
    assert pre_pr_check._is_distinctive_symbol("review_args") is True
    assert pre_pr_check._is_distinctive_symbol("DiscoveryResult") is True

    # 10. Separate mypy cache directories are configured for native vs win32 runs.
    mypy_cmds = pre_pr_check._mypy_commands(ROOT, "2.5.0")
    assert len(mypy_cmds) == 2
    assert ".mypy_cache/native" in mypy_cmds[0][1]
    assert ".mypy_cache/win32" in mypy_cmds[1][1]

    # 11. T952 docs_skill: new docs/probe/SKILL.md selects 0 other repo tests (no SKILL.md fan-out).
    res_docs_skill = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=["docs/probe/SKILL.md"], diff="")
    assert [t for t in res_docs_skill.test_files if t != "tests/test_pre_pr_selection.py"] == []
    assert res_docs_skill.browser_tests == []


def test_real_board_repo_isolated_helper_narrowing_with_ast(tmp_path: pathlib.Path) -> None:
    """Verify AST-based isolated helper narrowing on real board/core/config.py, board/core/payload.py, and board/core/web.py sources."""
    cfg_src = (ROOT / "board" / "core" / "config.py").read_text(encoding="utf-8")
    # Adding a brand-new unused helper classifies as isolated_defs with closure={new_name}.
    kind, closure = pre_pr_check._python_change_summary(
        cfg_src,
        cfg_src + "\n\ndef _isolated_probe_helper(x: int) -> int:\n    return x + 1\n",
    )
    assert kind == "isolated_defs"
    assert closure == {"_isolated_probe_helper"}

    # Editing parse_dotenv (called by load_dotenv at module level) escalates to full 'module'.
    tree = ast.parse(cfg_src)
    parse_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "parse_dotenv")
    lines = cfg_src.splitlines(keepends=True)
    last = parse_fn.body[-1]
    assert last.end_lineno is not None
    lines.insert(last.end_lineno, f"{' ' * last.col_offset}_probe = 1\n")
    kind_mod, _ = pre_pr_check._python_change_summary(cfg_src, "".join(lines))
    assert kind_mod == "module"

    # Comment-only / docstring-only edits (including T952 payload Feed docstring) classify as non_functional.
    kind_comment, _ = pre_pr_check._python_change_summary(cfg_src, cfg_src + "\n# trailing comment\n")
    assert kind_comment == "non_functional"
    payload_src = (ROOT / "board" / "core" / "payload.py").read_text(encoding="utf-8")
    # The T952 evidence edit: fail loudly if the docstring text moves instead of silently skipping the check.
    assert "The live updates:" in payload_src, "board/core/payload.py no longer has the T952 'The live updates:' docstring"
    kind_payload_doc, _ = pre_pr_check._python_change_summary(
        payload_src,
        payload_src.replace("The live updates:", "The current live updates:", 1),
    )
    assert kind_payload_doc == "non_functional"


@pytest.mark.parametrize("rel", ["eslint.config.mjs", "package.json", "package-lock.json", "static/board.js"])
def test_lint_config_or_npm_manifest_edit_alone_still_runs_js_checks(rel: str) -> None:
    diff = f"diff --git a/{rel} b/{rel}\n--- a/{rel}\n+++ b/{rel}\n@@ -1,1 +1,2 @@\n+const changed = 1;\n"
    res = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=[rel], diff=diff)
    labels = [label for label, _cmd, _env in pre_pr_check._static_check_steps(ROOT, "HEAD", "2.5.0", discovery=res)]
    assert "node --check static/board.js" in labels, labels
    assert not any(label.startswith("mypy") or label == "ruff" for label in labels), labels


def test_docs_only_edit_runs_no_js_checks() -> None:
    rel = "docs/engines.md"
    diff = f"diff --git a/{rel} b/{rel}\n--- a/{rel}\n+++ b/{rel}\n@@ -1,1 +1,2 @@\n+A note.\n"
    res = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=[rel], diff=diff)
    labels = [label for label, _cmd, _env in pre_pr_check._static_check_steps(ROOT, "HEAD", "2.5.0", discovery=res)]
    assert "node --check static/board.js" not in labels, labels


def _js_repo(tmp_path: pathlib.Path, *, with_eslint: bool) -> pathlib.Path:
    root = tmp_path / "repo"
    (root / "static").mkdir(parents=True)
    shutil.copyfile(ROOT / "static" / "board.js", root / "static" / "board.js")
    shutil.copyfile(ROOT / "eslint.config.mjs", root / "eslint.config.mjs")
    if with_eslint:
        fake = root / "node_modules" / ".bin" / ("eslint.cmd" if os.name == "nt" else "eslint")
        fake.parent.mkdir(parents=True)
        fake.write_text("@exit /b 0\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake.chmod(0o755)
    return root


def _config_only_discovery() -> object:
    rel = "eslint.config.mjs"
    diff = f"diff --git a/{rel} b/{rel}\n--- a/{rel}\n+++ b/{rel}\n@@ -1,1 +1,2 @@\n+export const strict = true;\n"
    return pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=[rel], diff=diff)


def test_eslint_step_selected_with_installed_eslint_for_config_only_edit(tmp_path: pathlib.Path) -> None:
    root = _js_repo(tmp_path, with_eslint=True)
    res = _config_only_discovery()
    steps = {label: cmd for label, cmd, _env in pre_pr_check._static_check_steps(root, "HEAD", "2.5.0", discovery=res)}
    assert "eslint static/board.js" in steps, sorted(steps)
    assert pathlib.Path(steps["eslint static/board.js"][0]).parent == root / "node_modules" / ".bin"
    assert steps["eslint static/board.js"][1:] == ["static/board.js"]
    assert pre_pr_check.eslint_missing_note(root, res) is None
    # The fake binary really runs as the selected step would.
    proc = subprocess.run(steps["eslint static/board.js"], cwd=root, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("rel", ["eslint.config.mjs", "package.json", "package-lock.json", "static/board.js"])
def test_eslint_missing_note_fires_whenever_eslint_step_is_selected(tmp_path: pathlib.Path, rel: str) -> None:
    root = _js_repo(tmp_path, with_eslint=False)
    diff = f"diff --git a/{rel} b/{rel}\n--- a/{rel}\n+++ b/{rel}\n@@ -1,1 +1,2 @@\n+const changed = 1;\n"
    res = pre_pr_check.discover_affected_tests(ROOT, "HEAD", changed=[rel], diff=diff)
    note = pre_pr_check.eslint_missing_note(root, res)
    assert note is not None and rel in note and "not installed" in note, note
    docs = pre_pr_check.discover_affected_tests(
        ROOT, "HEAD", changed=["docs/engines.md"],
        diff="diff --git a/docs/engines.md b/docs/engines.md\n--- a/docs/engines.md\n+++ b/docs/engines.md\n@@ -1,1 +1,2 @@\n+x\n",
    )
    assert pre_pr_check.eslint_missing_note(root, docs) is None


@pytest.mark.parametrize("with_eslint", [False, True])
def test_real_run_prints_eslint_missing_note_for_config_only_edit(tmp_path: pathlib.Path, with_eslint: bool) -> None:
    """Run the real script on a git repository whose only change is eslint.config.mjs and read what it prints."""
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", str(origin), str(repo))
    (repo / "scripts").mkdir()
    shutil.copyfile(ROOT / "scripts" / "pre_pr_check.py", repo / "scripts" / "pre_pr_check.py")
    (repo / "static").mkdir()
    (repo / "static" / "board.js").write_text("const answer = 42;\nexport { answer };\n", encoding="utf-8")
    (repo / "eslint.config.mjs").write_text("export default [];\n", encoding="utf-8")
    (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    _git(repo, "checkout", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    _git(repo, "push", "-u", "origin", "main")
    _git(repo, "checkout", "-b", "feature")
    if with_eslint:
        fake = repo / "node_modules" / ".bin" / ("eslint.cmd" if os.name == "nt" else "eslint")
        fake.parent.mkdir(parents=True)
        fake.write_text("@exit /b 0\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake.chmod(0o755)
    (repo / "eslint.config.mjs").write_text("export default [{ rules: {} }];\n", encoding="utf-8")
    _git(repo, "commit", "-am", "lint config only")

    proc, _dt = _run_check(repo, "--base", "origin/main")
    out = proc.stdout + proc.stderr
    note = "ESLint step selected (eslint.config.mjs) but local node_modules/.bin/eslint is not installed"
    if with_eslint:
        assert note not in out, out
        assert "==> eslint static/board.js" in out, out
    else:
        assert note in out, out
        assert "==> eslint static/board.js" not in out, out
    assert "node --check static/board.js" in out, out

"""Packaging and runtime asset resolution tests for ``pyproject.toml`` wheel builds."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile

import pytest

os.environ.setdefault("BOARD_DATA", tempfile.mkdtemp(prefix="board-wheel-test-"))

from board import agents, cli, config, pagefiles, policy, prompts

ROOT = Path(__file__).resolve().parents[1]


def test_pyproject_declares_build_system_script_and_bundled_assets():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    build = data.get("build-system") or {}
    assert build.get("build-backend") == "hatchling.build"
    assert any("hatchling" in req for req in build.get("requires", []))

    scripts = (data.get("project") or {}).get("scripts") or {}
    assert scripts.get("board") == "board.cli:main"

    uv_cfg = (data.get("tool") or {}).get("uv") or {}
    assert uv_cfg.get("package") is not False

    wheel_cfg = (((data.get("tool") or {}).get("hatch") or {}).get("build") or {}).get("targets", {}).get("wheel", {})
    assert "board" in wheel_cfg.get("packages", [])
    force_include = wheel_cfg.get("force-include") or {}
    assert force_include.get("static") == "board/_assets/static"
    assert force_include.get("prompts") == "board/_assets/prompts"
    assert force_include.get("board-settings.example.json") == "board/_assets/board-settings.example.json"
    assert force_include.get("authority.example.md") == "board/_assets/authority.example.md"
    assert force_include.get("policy.example.json") == "board/_assets/policy.example.json"
    assert force_include.get("deploy/vps") == "board/_assets/deploy/vps"


def test_cli_help_version_and_check_assets(capsys):
    with pytest.raises(SystemExit) as exc_help:
        cli.main(["--help"])
    assert exc_help.value.code == 0
    assert "Board:" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc_ver:
        cli.main(["--version"])
    assert exc_ver.value.code == 0
    assert "board " in capsys.readouterr().out

    rc = cli.main(["--check-assets"])
    assert rc == 0
    assert "bundled assets verified" in capsys.readouterr().out


def test_asset_helpers_work_in_editable_and_simulated_wheel_layout(tmp_path, monkeypatch):
    # Editable repo checkout path works directly.
    html = config.read_asset_bytes("static/index.html")
    assert b"<!doctype html>" in html.lower() or b"<html" in html.lower()
    orch = config.read_asset_text("prompts/orchestrator-prompt.md")
    assert len(orch) > 100

    # Simulate an installed wheel where _FOLDER (site-packages) does NOT contain static/ or prompts/,
    # only board/_assets/ does.
    fake_site = tmp_path / "site-packages"
    fake_assets = fake_site / "board" / "_assets"
    (fake_assets / "static").mkdir(parents=True)
    (fake_assets / "prompts").mkdir(parents=True)
    (fake_assets / "static" / "index.html").write_bytes(b"<html>wheel-ok</html>")
    (fake_assets / "prompts" / "orchestrator-prompt.md").write_text("Wheel prompt {port}", encoding="utf-8")

    monkeypatch.setattr(config, "_FOLDER", fake_site)
    monkeypatch.setattr(config, "HERE", fake_site)
    monkeypatch.setattr(config, "_PACKAGED_ASSETS", fake_assets)
    monkeypatch.setattr(pagefiles, "REPO", fake_site)
    pagefiles.reset()
    try:
        assert config.read_asset_bytes("static/index.html") == b"<html>wheel-ok</html>"
        assert config.asset_path("prompts/orchestrator-prompt.md") == fake_assets / "prompts" / "orchestrator-prompt.md"
        assert pagefiles.read("static/index.html") == b"<html>wheel-ok</html>"
        assert "Wheel prompt" in prompts.prompt_for("ORCH", {})
    finally:
        pagefiles.reset()


def test_policy_and_agents_have_assets_fallback_ready():
    assert policy.PROVIDER_CLI
    assert len(agents.ADAPTER_FILES) >= 1
    for rel in agents.RUNTIME_FILES:
        assert agents._read_runtime_file(rel)


def test_build_wheel_inspect_contents_and_smoke_import(tmp_path):
    """Build a real .whl into tmp_path, audit its contents with zipfile, and smoke-test running from it."""
    uv_bin = shutil.which("uv")
    if not uv_bin:
        pytest.skip("uv not installed in environment")

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    build = subprocess.run(
        [uv_bin, "build", "--wheel", "--out-dir", str(dist_dir)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert build.returncode == 0, f"uv build --wheel failed:\nSTDOUT:\n{build.stdout}\nSTDERR:\n{build.stderr}"

    wheels = list(dist_dir.glob("board-*.whl"))
    assert len(wheels) == 1, f"expected 1 wheel, found: {wheels}"
    wheel_path = wheels[0]

    with zipfile.ZipFile(wheel_path, "r") as zf:
        names = set(zf.namelist())

    # Required runtime code and bundled assets MUST be present.
    expected_present = (
        "board/__init__.py",
        "board/app.py",
        "board/cli.py",
        "board/db.py",
        "board/resources.py",
        "board/keyhole.py",
        "board/gates/policy_hook.py",
        "board/_assets/static/index.html",
        "board/_assets/static/board.js",
        "board/_assets/static/board.css",
        "board/_assets/prompts/orchestrator-prompt.md",
        "board/_assets/board-settings.example.json",
        "board/_assets/authority.example.md",
        "board/_assets/policy.example.json",
    )
    for member in expected_present:
        assert member in names, f"missing expected wheel member: {member}"
    assert any(n.startswith("board/_assets/deploy/vps/") and n.endswith(".py") for n in names)

    # Secrets, local data, git metadata, and tests MUST NEVER leak into the wheel.
    forbidden_prefixes = ("tests/", "data/", ".git/", ".env", "docs/")
    forbidden_exact = {"board-settings.json", "authority.md", "policy.json"}
    leaked = [
        n
        for n in names
        if n.startswith(forbidden_prefixes)
        or Path(n).name in forbidden_exact
        or n.endswith((".db", ".sqlite", ".sqlite3", ".env"))
    ]
    assert leaked == [], f"forbidden files leaked into wheel: {leaked}"

    # Unpack the wheel into a clean directory outside the repo and run a real import + CLI smoke test!
    unpacked = tmp_path / "unpacked"
    with zipfile.ZipFile(wheel_path, "r") as zf:
        zf.extractall(unpacked)

    smoke_data = tmp_path / "smoke-data"
    env = {
        **os.environ,
        "PYTHONPATH": str(unpacked),
        "BOARD_DATA": str(smoke_data),
        "BOARD_DOTENV": "0",
    }
    help_run = subprocess.run(
        [sys.executable, "-m", "board.cli", "--help"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert help_run.returncode == 0, help_run.stderr
    assert "Board:" in help_run.stdout

    assets_run = subprocess.run(
        [sys.executable, "-m", "board.cli", "--check-assets"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert assets_run.returncode == 0, assets_run.stderr
    assert "bundled assets verified" in assets_run.stdout

    # Verify board imports from the unpacked wheel (not the repo), resolves pagefiles & prompts cleanly,
    # and keeps POLICY_FILE aligned with _USER_CONFIG_BASE while protecting rights files.
    xdg_data = tmp_path / "xdg-data"
    env["XDG_DATA_HOME"] = str(xdg_data)
    env.pop("BOARD_POLICY", None)
    env.pop("BOARD_SETTINGS", None)
    env.pop("BOARD_AUTHORITY", None)
    env.pop("BOARD_HOME", None)
    import_code = "\n".join([
        "import pathlib, board, board.agents as ag, board.config as cfg, board.pagefiles as pf, board.prompts as pr, board.policy as pol, board.resources, board.keyhole",
        "p = pathlib.Path(board.__file__).resolve()",
        "assert 'unpacked' in p.parts, str(p)",
        "assert cfg.IS_PACKAGED_INSTALL is True",
        "assert pol.IS_PACKAGED_INSTALL is True",
        "assert pol._USER_CONFIG_BASE == cfg._USER_CONFIG_BASE, (pol._USER_CONFIG_BASE, cfg._USER_CONFIG_BASE)",
        "assert pol.POLICY_FILE == cfg._USER_CONFIG_BASE / 'policy.json', pol.POLICY_FILE",
        "assert b'<html' in pf.read('static/index.html').lower()",
        "assert len(pr.prompt_for('ORCH', {})) > 100",
        "assert pol.PROVIDER_CLI",
        "ask = ag.edit_rules(never=False)['ask']",
        "for target in (pol.POLICY_FILE, cfg.SETTINGS_FILE, cfg.AUTHORITY_FILE):",
        "    assert any(target.name in r and cfg._USER_CONFIG_BASE.as_posix().lstrip('/') in r for r in ask), (target, ask)",
        "    v = pol.file_verdict('Write', {'file_path': str(target)}, str(cfg._USER_CONFIG_BASE), str(cfg.DATA))",
        "    assert v.action != 'allow', (target, v)",
        "print('WHEEL_SMOKE_OK')",
    ])
    smoke = subprocess.run(
        [sys.executable, "-c", import_code],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert smoke.returncode == 0, f"wheel import smoke failed:\nSTDOUT:\n{smoke.stdout}\nSTDERR:\n{smoke.stderr}"
    assert "WHEEL_SMOKE_OK" in smoke.stdout


def test_rights_protection_covers_custom_settings_authority_and_policy_paths(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "user-config"
    cfg_dir.mkdir()
    custom_policy = cfg_dir / "policy.json"
    custom_settings = cfg_dir / "board-settings.json"
    custom_authority = cfg_dir / "authority.md"

    monkeypatch.setattr(policy, "POLICY_FILE", custom_policy)
    monkeypatch.setattr(config, "SETTINGS_FILE", custom_settings)
    monkeypatch.setattr(config, "AUTHORITY_FILE", custom_authority)
    monkeypatch.delenv("BOARD_POLICY", raising=False)

    ask_rules = agents.edit_rules(never=False)["ask"]
    for target in (custom_policy, custom_settings, custom_authority):
        expected = f"Edit(/{target.resolve().as_posix()})"
        assert expected in ask_rules, (expected, ask_rules)
        verdict = policy.file_verdict("Write", {"file_path": str(target)}, str(cfg_dir), str(tmp_path / "data"))
        assert verdict.action == "user", (target, verdict)
        assert "machine-setup" in verdict.classes



def _packaged_probe(tmp_path, code, *, cwd=None):
    """Run code in a fresh interpreter that imports board from a copy laid out like a wheel install (no server.py, no .git)."""
    site = tmp_path / "venv" / "lib" / "python3" / "site-packages"
    shutil.copytree(ROOT / "board", site / "board", ignore=shutil.ignore_patterns("__pycache__", "_assets"))
    assets = site / "board" / "_assets"
    assets.mkdir()
    for name in ("board-settings.example.json", "authority.example.md", "policy.example.json"):
        shutil.copyfile(ROOT / name, assets / name)
    for sub in ("static", "prompts"):
        shutil.copytree(ROOT / sub, assets / sub)
    (assets / "deploy").mkdir()
    shutil.copytree(ROOT / "deploy" / "vps", assets / "deploy" / "vps")
    data = tmp_path / "explicit-data"
    xdg = tmp_path / "xdg"
    env = {k: v for k, v in os.environ.items() if k not in ("BOARD_SETTINGS", "BOARD_AUTHORITY", "BOARD_HOME", "BOARD_POLICY")}
    env.update(PYTHONPATH=str(site), BOARD_DATA=str(data), XDG_DATA_HOME=str(xdg), HOME=str(tmp_path / "home"), BOARD_DOTENV="0")
    work = cwd or tmp_path
    run = subprocess.run([sys.executable, "-c", code], cwd=str(work), env=env, capture_output=True, text=True, timeout=60, check=False)
    return run, data, xdg, site


def test_packaged_explicit_data_holds_user_files_and_first_boot_copy_succeeds(tmp_path):
    code = "\n".join([
        "import board.config as c",
        "assert c.IS_PACKAGED_INSTALL is True",
        "assert c.SETTINGS_FILE.parent == c.DATA and c.AUTHORITY_FILE.parent == c.DATA, (c.SETTINGS_FILE, c.DATA)",
        "made = c.copy_examples()",
        "assert sorted(made) == ['authority.md', 'board-settings.json'], made",
        "print('OK')",
    ])
    run, data, xdg, _ = _packaged_probe(tmp_path, code)
    assert run.returncode == 0 and "OK" in run.stdout, run.stderr
    assert (data / "board-settings.json").is_file() and (data / "authority.md").is_file()
    assert not xdg.exists(), "an explicit data folder must not touch XDG_DATA_HOME"


def test_copy_examples_creates_missing_parent_folder(tmp_path, monkeypatch):
    example = tmp_path / "ex.json"
    example.write_text("{}", encoding="utf-8")
    real = tmp_path / "no" / "such" / "dir" / "board-settings.json"
    monkeypatch.setattr(config, "LOCAL_FILES", ((real, example),))
    assert config.copy_examples() == ["board-settings.json"]
    assert real.read_text(encoding="utf-8") == "{}"


def test_packaged_orch_and_default_folder_never_use_site_packages(tmp_path):
    work = tmp_path / "project"
    work.mkdir()
    code = "\n".join([
        "import os, pathlib",
        "from board import config, threads",
        "assert config.IS_PACKAGED_INSTALL is True",
        "assert 'site-packages' in config.HERE.parts",
        "cwd = str(pathlib.Path.cwd().resolve())",
        "df = threads.default_folder()",
        "assert 'site-packages' not in pathlib.Path(df).parts and df == cwd, (df, cwd)",
        "assert threads._packaged_workdir() == cwd",
        "os.chdir(config.HERE)",
        "assert threads._packaged_workdir() == str(config.DATA)",
        "print('OK')",
    ])
    run, _, _, _ = _packaged_probe(tmp_path, code, cwd=work)
    assert run.returncode == 0 and "OK" in run.stdout, run.stderr

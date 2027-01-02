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

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("BOARD_DATA", tempfile.mkdtemp(prefix="board-wheel-test-"))

from board import agents, cli, config, pagefiles, policy, prompts, store, threads


def test_pyproject_declares_build_system_script_and_bundled_assets():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    build = data.get("build-system") or {}
    assert build.get("build-backend") == "hatchling.build"
    assert any("hatchling" in req for req in build.get("requires", []))

    scripts = (data.get("project") or {}).get("scripts") or {}
    assert scripts.get("board") == "board.core.cli:main"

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
    assert force_include.get("plugins/template") == "board/_assets/plugins/template"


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
    # An installed wheel has no git commit it started from; another test in the same process may have marked one
    # (selfupdate.mark_start), which makes pagefiles insist on reading the page from git.
    monkeypatch.setattr(pagefiles.selfupdate, "START", "")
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
        "board/store/__init__.py",
        "board/store/core.py",
        "board/store/db.py",
        "board/store/backend.py",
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
        "board/_assets/plugins/template/plugin.json",
        "board/_assets/plugins/template/plugin.py",
        "board/_assets/plugins/template/README.md",
        "board/_assets/plugins/template/tests/test_plugin.py",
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

    # `board plugin init` works from the wheel alone and its output installs.
    init_run = subprocess.run(
        [sys.executable, "-m", "board.cli", "plugin", "init", "wheel-demo", "--dir", str(tmp_path / "scaffold")],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert init_run.returncode == 0, init_run.stderr
    install_run = subprocess.run(
        [sys.executable, "-m", "board.cli", "plugin", "install", str(tmp_path / "scaffold" / "wheel-demo")],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=60, check=False,
    )
    assert install_run.returncode == 0, install_run.stderr

    # Verify board imports from the unpacked wheel (not the repo), resolves pagefiles & prompts cleanly,
    # keeps POLICY_FILE aligned with _USER_CONFIG_BASE (resolved from explicit BOARD_DATA), copies examples
    # without needing XDG_DATA_HOME/LOCALAPPDATA, and defaults ORCH/default_folder to cwd rather than site-packages.
    xdg_data = tmp_path / "xdg-data"
    local_appdata = tmp_path / "local-appdata"
    work_cwd = tmp_path / "user-project"
    work_cwd.mkdir()
    env["XDG_DATA_HOME"] = str(xdg_data)
    env["LOCALAPPDATA"] = str(local_appdata)
    env.pop("BOARD_POLICY", None)
    env.pop("BOARD_SETTINGS", None)
    env.pop("BOARD_AUTHORITY", None)
    env.pop("BOARD_HOME", None)
    import_code = "\n".join([
        "import pathlib, board, board.agents as ag, board.config as cfg, board.pagefiles as pf, board.prompts as pr, board.policy as pol, board.store as st, board.threads as th, board.resources, board.keyhole",
        "p = pathlib.Path(board.__file__).resolve()",
        "assert 'unpacked' in p.parts, str(p)",
        "assert cfg.IS_PACKAGED_INSTALL is True",
        "assert pol.IS_PACKAGED_INSTALL is True",
        "assert cfg._USER_CONFIG_BASE == cfg.DATA, (cfg._USER_CONFIG_BASE, cfg.DATA)",
        "assert pol._USER_CONFIG_BASE == cfg._USER_CONFIG_BASE, (pol._USER_CONFIG_BASE, cfg._USER_CONFIG_BASE)",
        "assert pol.POLICY_FILE == cfg._USER_CONFIG_BASE / 'policy.json', pol.POLICY_FILE",
        "assert sorted(cfg.copy_examples()) == ['authority.md', 'board-settings.json']",
        "assert (cfg.DATA / 'board-settings.json').is_file()",
        "assert (cfg.DATA / 'authority.md').is_file()",
        "st.state = {'threads': {}, 'messages': [], 'permissions': []}",
        "assert th.ensure_orch() is True",
        "orch = st.state['threads']['ORCH']",
        "expected_cwd = pathlib.Path.cwd()",
        "assert orch['where'] == str(expected_cwd), orch['where']",
        "assert orch['cwd'] == str(expected_cwd), orch['cwd']",
        "assert orch['whereShort'] == expected_cwd.name, orch['whereShort']",
        "assert th.default_folder() == str(expected_cwd), th.default_folder()",
        "assert b'<html' in pf.read('static/index.html').lower()",
        "assert len(pr.prompt_for('ORCH', {})) > 100",
        "assert pol.PROVIDER_CLI",
        "ask = ag.edit_rules(never=False)['ask']",
        "def _edit_rule(path_obj):",
        "    s = path_obj.resolve().as_posix()",
        "    if len(s) >= 2 and s[1] == ':' and s[0].isalpha():",
        "        s = '/' + s[0].lower() + s[2:]",
        "    return f'Edit(/{s})'",
        "for target in (pol.POLICY_FILE, cfg.SETTINGS_FILE, cfg.AUTHORITY_FILE):",
        "    assert _edit_rule(target) in ask, (target, ask)",
        "    v = pol.file_verdict('Write', {'file_path': str(target)}, str(cfg._USER_CONFIG_BASE), str(cfg.DATA))",
        "    assert v.action != 'allow', (target, v)",
        "print('WHEEL_SMOKE_OK')",
    ])
    smoke = subprocess.run(
        [sys.executable, "-c", import_code],
        cwd=str(work_cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert smoke.returncode == 0, f"wheel import smoke failed:\nSTDOUT:\n{smoke.stdout}\nSTDERR:\n{smoke.stderr}"
    assert "WHEEL_SMOKE_OK" in smoke.stdout
    assert not xdg_data.exists(), "explicit --data / BOARD_DATA must not depend on XDG_DATA_HOME"
    assert not local_appdata.exists(), "explicit --data / BOARD_DATA must not depend on LOCALAPPDATA"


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
        s = target.resolve().as_posix()
        if len(s) >= 2 and s[1] == ":" and s[0].isalpha():
            s = "/" + s[0].lower() + s[2:]
        expected = f"Edit(/{s})"
        assert expected in ask_rules, (expected, ask_rules)
        verdict = policy.file_verdict("Write", {"file_path": str(target)}, str(cfg_dir), str(tmp_path / "data"))
        assert verdict.action == "user", (target, verdict)
        assert "machine-setup" in verdict.classes


def test_copy_examples_creates_missing_parent_directories(tmp_path, monkeypatch):
    nested = tmp_path / "fresh-home" / ".local" / "share" / "board"
    settings_target = nested / "board-settings.json"
    authority_target = nested / "authority.md"
    assert not nested.exists()

    monkeypatch.setattr(config, "SETTINGS_FILE", settings_target)
    monkeypatch.setattr(config, "AUTHORITY_FILE", authority_target)
    monkeypatch.setattr(
        config,
        "LOCAL_FILES",
        (
            (settings_target, config.asset_path("board-settings.example.json")),
            (authority_target, config.asset_path("authority.example.md")),
        ),
    )

    made = config.copy_examples()
    assert sorted(made) == ["authority.md", "board-settings.json"]
    assert settings_target.is_file()
    assert authority_target.is_file()
    assert config.copy_examples() == []


def test_packaged_config_resolves_user_config_from_explicit_data_and_clean_home(tmp_path):
    """Simulate a wheel install in site-packages and verify clean-home first boot with and without BOARD_DATA."""
    fake_site = tmp_path / "venv" / "lib" / "python3.12" / "site-packages"
    pkg_dst = fake_site / "board"
    shutil.copytree(ROOT / "board", pkg_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    assets = pkg_dst / "_assets"
    assets.mkdir(parents=True, exist_ok=True)
    for name in ("board-settings.example.json", "authority.example.md", "policy.example.json"):
        shutil.copyfile(ROOT / name, assets / name)
    shutil.copytree(ROOT / "deploy" / "vps", assets / "deploy" / "vps")

    # Case 1: explicit BOARD_DATA on a brand-new HOME/XDG_DATA_HOME/LOCALAPPDATA -> self-contained in DATA.
    clean_home = tmp_path / "clean-home"
    clean_xdg = tmp_path / "clean-xdg"
    clean_local = tmp_path / "clean-local"
    explicit_data = tmp_path / "explicit-data"
    base_env = {
        **os.environ,
        "PYTHONPATH": str(fake_site),
        "HOME": str(clean_home),
        "USERPROFILE": str(clean_home),
        "XDG_DATA_HOME": str(clean_xdg),
        "LOCALAPPDATA": str(clean_local),
        "BOARD_DATA": str(explicit_data),
        "BOARD_DOTENV": "0",
    }
    for key in ("BOARD_SETTINGS", "BOARD_AUTHORITY", "BOARD_POLICY", "BOARD_HOME", "BOARD_READONLY"):
        base_env.pop(key, None)

    code_explicit = "\n".join([
        "import pathlib, board.config as cfg, board.policy as pol",
        "assert cfg.IS_PACKAGED_INSTALL is True",
        "assert pol.IS_PACKAGED_INSTALL is True",
        f"expected = pathlib.Path({str(explicit_data)!r})",
        "assert cfg.DATA == expected, cfg.DATA",
        "assert cfg._USER_CONFIG_BASE == expected, cfg._USER_CONFIG_BASE",
        "assert pol._USER_CONFIG_BASE == expected, pol._USER_CONFIG_BASE",
        "assert cfg.SETTINGS_FILE == expected / 'board-settings.json', cfg.SETTINGS_FILE",
        "assert cfg.AUTHORITY_FILE == expected / 'authority.md', cfg.AUTHORITY_FILE",
        "assert pol.POLICY_FILE == expected / 'policy.json', pol.POLICY_FILE",
        "assert sorted(cfg.copy_examples()) == ['authority.md', 'board-settings.json']",
        "assert cfg.SETTINGS_FILE.is_file() and cfg.AUTHORITY_FILE.is_file()",
    ])
    res1 = subprocess.run(
        [sys.executable, "-c", code_explicit],
        cwd=str(tmp_path),
        env=base_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res1.returncode == 0, f"explicit BOARD_DATA check failed:\n{res1.stdout}\n{res1.stderr}"
    assert not clean_xdg.exists()
    assert not clean_local.exists()

    # Case 2: explicit BOARD_SETTINGS / BOARD_AUTHORITY overrides are still honoured and parent dirs created.
    custom_cfg = tmp_path / "custom-override-dir"
    override_env = {
        **base_env,
        "BOARD_SETTINGS": str(custom_cfg / "my-settings.json"),
        "BOARD_AUTHORITY": str(custom_cfg / "my-authority.md"),
    }
    code_override = "\n".join([
        "import pathlib, board.config as cfg",
        "assert cfg.IS_PACKAGED_INSTALL is True",
        f"assert cfg.SETTINGS_FILE == pathlib.Path({str(custom_cfg / 'my-settings.json')!r})",
        f"assert cfg.AUTHORITY_FILE == pathlib.Path({str(custom_cfg / 'my-authority.md')!r})",
        "assert sorted(cfg.copy_examples()) == ['my-authority.md', 'my-settings.json']",
        "assert cfg.SETTINGS_FILE.is_file() and cfg.AUTHORITY_FILE.is_file()",
    ])
    res2 = subprocess.run(
        [sys.executable, "-c", code_override],
        cwd=str(tmp_path),
        env=override_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res2.returncode == 0, f"override check failed:\n{res2.stdout}\n{res2.stderr}"

    # Case 3: no BOARD_DATA and clean non-existent XDG_DATA_HOME/LOCALAPPDATA -> copy_examples creates dirs cleanly.
    default_env = dict(base_env)
    default_env.pop("BOARD_DATA", None)
    default_env["BOARD_READONLY"] = "1"  # ensure DATA isn't pre-created at import time; copy_examples must still work
    code_default = "\n".join([
        "import board.config as cfg",
        "assert cfg.IS_PACKAGED_INSTALL is True",
        "assert not cfg.SETTINGS_FILE.parent.exists()",
        "assert sorted(cfg.copy_examples()) == ['authority.md', 'board-settings.json']",
        "assert cfg.SETTINGS_FILE.is_file() and cfg.AUTHORITY_FILE.is_file()",
    ])
    res3 = subprocess.run(
        [sys.executable, "-c", code_default],
        cwd=str(tmp_path),
        env=default_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res3.returncode == 0, f"clean default-home copy_examples failed:\n{res3.stdout}\n{res3.stderr}"


def test_packaged_ensure_orch_and_default_folder_use_cwd_and_never_site_packages(tmp_path, monkeypatch):
    fake_site = tmp_path / "venv" / "lib" / "python3.12" / "site-packages"
    fake_pkg = fake_site / "board"
    fake_pkg.mkdir(parents=True)
    work_dir = tmp_path / "my-workspace"
    work_dir.mkdir()
    data_dir = tmp_path / "board-data"
    data_dir.mkdir()

    monkeypatch.setattr(config, "IS_PACKAGED_INSTALL", True)
    monkeypatch.setattr(config, "HERE", fake_site)
    monkeypatch.setattr(config, "DATA", data_dir)
    monkeypatch.setattr(config, "setting", lambda name, default=None: default)
    monkeypatch.setattr(store, "state", {"threads": {}, "messages": [], "permissions": []})

    # 1. Normal working directory -> ensure_orch and default_folder pick cwd, never site-packages.
    monkeypatch.chdir(work_dir)
    assert threads.ensure_orch() is True
    orch = store.state["threads"]["ORCH"]
    assert orch["where"] == str(work_dir)
    assert orch["cwd"] == str(work_dir)
    assert orch["whereShort"] == work_dir.name
    assert "site-packages" not in orch["where"].lower()
    assert threads.default_folder() == str(work_dir)

    # 2. If cwd is inside site-packages (or the installed package root) -> fall back to config.DATA.
    for bad_cwd in (fake_site, fake_pkg):
        monkeypatch.setattr(store, "state", {"threads": {}, "messages": [], "permissions": []})
        monkeypatch.chdir(bad_cwd)
        assert threads.ensure_orch() is True
        orch = store.state["threads"]["ORCH"]
        assert orch["where"] == str(data_dir)
        assert orch["cwd"] == str(data_dir)
        assert orch["whereShort"] == data_dir.name
        assert "site-packages" not in orch["where"].lower()
        assert threads.default_folder() == str(data_dir)

    # 3. If Path.cwd() raises OSError -> fall back to config.DATA.
    monkeypatch.setattr(store, "state", {"threads": {}, "messages": [], "permissions": []})
    monkeypatch.setattr(Path, "cwd", classmethod(lambda cls: (_ for _ in ()).throw(OSError("gone"))))
    assert threads.ensure_orch() is True
    orch = store.state["threads"]["ORCH"]
    assert orch["where"] == str(data_dir)
    assert orch["cwd"] == str(data_dir)
    assert threads.default_folder() == str(data_dir)


def test_source_checkout_ensure_orch_and_default_folder_stay_backward_compatible(tmp_path, monkeypatch):
    work_dir = tmp_path / "elsewhere"
    work_dir.mkdir()
    monkeypatch.setattr(config, "IS_PACKAGED_INSTALL", False)
    monkeypatch.setattr(config, "setting", lambda name, default=None: default)
    monkeypatch.setattr(store, "state", {"threads": {}, "messages": [], "permissions": []})
    monkeypatch.chdir(work_dir)

    assert threads.ensure_orch() is True
    orch = store.state["threads"]["ORCH"]
    assert orch["where"] == str(config.HERE)
    assert orch["cwd"] == str(config.HERE)
    assert orch["whereShort"] == config.HERE.name
    assert threads.default_folder() == str(config.HERE.parent)


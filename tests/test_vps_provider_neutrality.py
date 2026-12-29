"""Regression checks that VPS deployment scripts, templates, and docs stay strictly provider-neutral.

Every provider-specific token (provider name, CLI, env var names, default machine size, and datacenter location codes)
is discovered dynamically from the single adapter module in deploy/vps/ so this test itself carries no provider or
datacenter literals.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
VPS_DIR = ROOT / "deploy" / "vps"
BINARY_SUFFIXES = frozenset({".png", ".webm", ".jpg", ".jpeg", ".gif", ".ico", ".woff2", ".pdf", ".svg", ".ttf"})
DATA_URI_RE = re.compile(r"data:[^;\s\"']+;base64,[A-Za-z0-9+/=]+")
DATACENTER_CODE_RE = re.compile(
    r"\b(?:[a-z]{2}-(?:north|south|east|west|central)-\d+|[a-z]{2,4}\d+-dc\d+|"
    r"[a-z]{3,12}\s+(?:west|east|north|south)\s+central)\b",
    re.IGNORECASE,
)

REQUIRED_ADAPTER_EXPORTS = (
    "CLI",
    "CLI_PATH_ENV",
    "TOKEN_ENV",
    "DEFAULT_SIZE",
    "DEFAULT_LOCATIONS",
    "DEFAULT_IMAGE",
    "SIGN_IN_HINT",
    "credentials_ready",
    "ensure_ssh_key",
    "ensure_firewall",
    "server_exists",
    "create_server",
    "firewall_applied",
    "server_ip",
    "snapshot_server",
    "delete_server",
)


def _discover_adapters() -> list[Path]:
    found: list[Path] = []
    for path in sorted(VPS_DIR.glob("*.py")):
        if re.search(r'^CLI = "[\w.-]+"', path.read_text(encoding="utf-8"), re.MULTILINE):
            found.append(path)
    return found


def _load_adapter(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("vps_provider_adapter_audit", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tracked_text_files() -> list[Path]:
    proc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.pager=cat", "--no-pager", "ls-files"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    out: list[Path] = []
    for rel in proc.stdout.splitlines():
        path = ROOT / rel
        if path.is_file() and path.suffix.lower() not in BINARY_SUFFIXES:
            out.append(path)
    return out


def _adapter_tokens(adapter_path: Path, adapter: ModuleType) -> tuple[list[str], list[str]]:
    locations = [loc.strip() for loc in str(adapter.DEFAULT_LOCATIONS).split(",") if loc.strip()]
    assert locations, "provider adapter must declare at least one default location"
    substring_tokens = [adapter_path.stem, str(adapter.CLI), str(adapter.TOKEN_ENV)]
    word_tokens = [str(adapter.CLI_PATH_ENV), str(adapter.DEFAULT_SIZE), *locations]
    return substring_tokens, word_tokens


def test_single_provider_adapter_isolated_in_deploy_vps():
    adapters = _discover_adapters()
    assert len(adapters) == 1, f"expected exactly one provider adapter in deploy/vps/, found {adapters}"
    adapter_path = adapters[0]
    assert not (ROOT / "deploy" / adapter_path.stem).exists()
    adapter = _load_adapter(adapter_path)
    missing = [name for name in REQUIRED_ADAPTER_EXPORTS if not hasattr(adapter, name)]
    assert missing == [], f"{adapter_path.name} is missing required exports: {missing}"


def test_no_provider_cli_size_or_datacenter_identifiers_leak_outside_adapter():
    adapter_path = _discover_adapters()[0]
    adapter = _load_adapter(adapter_path)
    substring_tokens, word_tokens = _adapter_tokens(adapter_path, adapter)
    sub_re = re.compile("|".join(re.escape(t) for t in substring_tokens), re.IGNORECASE)
    word_re = re.compile(r"\b(?:" + "|".join(re.escape(t) for t in word_tokens) + r")\b", re.IGNORECASE)

    scanned: set[str] = set()
    leaks: list[str] = []
    for path in _tracked_text_files():
        if path.resolve() == adapter_path.resolve():
            continue
        rel = path.relative_to(ROOT).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        scanned.add(rel)
        cleaned = DATA_URI_RE.sub("", text)
        for lineno, line in enumerate(cleaned.splitlines(), 1):
            hits = sorted(set(sub_re.findall(line) + word_re.findall(line)))
            if hits:
                leaks.append(f"{rel}:{lineno}: {hits}")

    # Confirm the scan actually inspected core deployment, docs, and policy files.
    for expected in (
        "deploy/vps/create_board_server.py",
        "deploy/vps/server_lifecycle.py",
        "deploy/vps/render_cloud_init.py",
        "deploy/vps/cloud-init.yaml.tmpl",
        "deploy/linux/setup-server.sh",
        "docs/vps.md",
        "docs/fleet.md",
        "board/fleet.py",
        "board/policy.py",
    ):
        assert expected in scanned, f"expected {expected} to be scanned"
    assert leaks == [], f"provider/datacenter literals leaked outside {adapter_path.relative_to(ROOT)}:\n" + "\n".join(leaks[:20])


def test_vps_generic_files_and_docs_contain_no_datacenter_or_region_codes():
    adapter_path = _discover_adapters()[0]
    targets = [p for p in sorted(VPS_DIR.iterdir()) if p.is_file() and p.resolve() != adapter_path.resolve()]
    targets.extend([ROOT / "docs" / "vps.md", ROOT / "docs" / "fleet.md"])

    leaks: list[str] = []
    for path in targets:
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            hits = DATACENTER_CODE_RE.findall(line)
            if hits:
                leaks.append(f"{path.relative_to(ROOT).as_posix()}:{lineno}: {hits}")
    assert leaks == [], "datacenter/region literals found in provider-neutral VPS files/docs:\n" + "\n".join(leaks)

    vps_docs = (ROOT / "docs" / "vps.md").read_text(encoding="utf-8")
    for required in ("BOARD_VPS_PROVIDER", "BOARD_VPS_SIZE", "BOARD_VPS_LOCATIONS", "BOARD_VPS_IMAGE", "server_lifecycle.py delete"):
        assert required in vps_docs, f"docs/vps.md should document {required}"


@pytest.mark.parametrize("script_name", ["create_board_server.py", "server_lifecycle.py"])
def test_vps_scripts_help_works_without_provider_and_leaks_nothing(script_name: str):
    adapter_path = _discover_adapters()[0]
    adapter = _load_adapter(adapter_path)
    substring_tokens, word_tokens = _adapter_tokens(adapter_path, adapter)
    env = {k: v for k, v in os.environ.items() if k != "BOARD_VPS_PROVIDER"}

    done = subprocess.run(
        [sys.executable, "-I", str(VPS_DIR / script_name), "--help"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    combined = (done.stdout + "\n" + done.stderr).lower()
    for token in substring_tokens:
        assert token.lower() not in combined, (script_name, token)
    for token in word_tokens:
        assert not re.search(rf"\b{re.escape(token.lower())}\b", combined), (script_name, token)


NEUTRAL_ADAPTER_NO_DEFAULTS = """
import json, os
SIGN_IN_HINT = "set NEUTRAL_TOKEN"
DEFAULT_SIZE = ""
DEFAULT_LOCATIONS = ""
def _log(*args):
    with open(os.environ["ADAPTER_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps(list(args)) + "\\n")
def credentials_ready(): return True
def server_exists(name): return False
def ensure_ssh_key(pub, label): return "key-1"
def ensure_firewall(name, rules): return "fw-1"
def create_server(name, size, location, ssh_key, firewall, user_data, image=None):
    _log("create", name, size, location, image)
def firewall_applied(name, firewall_id): return firewall_id == "fw-1"
def server_ip(name): return "192.0.2.99"
def snapshot_server(name, description): return "snap-1"
def delete_server(name): return True
"""


def test_create_script_env_overrides_and_adapter_validation(tmp_path: Path):
    folder = tmp_path / "vps"
    folder.mkdir()
    for script in ("create_board_server.py", "server_lifecycle.py"):
        (folder / script).write_text((VPS_DIR / script).read_text(encoding="utf-8"), encoding="utf-8")
    (folder / "neutral.py").write_text(NEUTRAL_ADAPTER_NO_DEFAULTS, encoding="utf-8")
    (folder / "incomplete.py").write_text('SIGN_IN_HINT = "x"\n', encoding="utf-8")
    key = tmp_path / "id.pub"
    key.write_text("ssh-ed25519 AAAA test\n", encoding="utf-8")
    log_path = tmp_path / "adapter.log"

    base_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"BOARD_VPS_PROVIDER", "BOARD_VPS_SIZE", "BOARD_VPS_LOCATIONS", "BOARD_VPS_IMAGE"}
    }
    base_env["ADAPTER_LOG"] = str(log_path)

    # 1. Fails closed when neither CLI flags, env vars, nor adapter defaults provide size/location.
    missing_size = subprocess.run(
        [sys.executable, "-I", str(folder / "create_board_server.py"), "--ssh-key", str(key), "--admin-ip", "8.8.8.8"],
        env={**base_env, "BOARD_VPS_PROVIDER": "neutral"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert missing_size.returncode == 2
    assert "BOARD_VPS_SIZE" in missing_size.stderr

    missing_loc = subprocess.run(
        [sys.executable, "-I", str(folder / "create_board_server.py"), "--ssh-key", str(key), "--admin-ip", "8.8.8.8"],
        env={**base_env, "BOARD_VPS_PROVIDER": "neutral", "BOARD_VPS_SIZE": "tier-s"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert missing_loc.returncode == 2
    assert "BOARD_VPS_LOCATIONS" in missing_loc.stderr

    # 2. Provider-neutral env overrides pass through cleanly to the adapter.
    via_env = subprocess.run(
        [sys.executable, "-I", str(folder / "create_board_server.py"), "--name", "board-env", "--ssh-key", str(key), "--admin-ip", "8.8.8.8"],
        env={
            **base_env,
            "BOARD_VPS_PROVIDER": "neutral",
            "BOARD_VPS_SIZE": "tier-s",
            "BOARD_VPS_LOCATIONS": "zone-a,zone-b",
            "BOARD_VPS_IMAGE": "img-42",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert via_env.returncode == 0, via_env.stderr

    # 3. Explicit CLI flags override BOARD_VPS_* environment variables.
    via_cli = subprocess.run(
        [
            sys.executable,
            "-I",
            str(folder / "create_board_server.py"),
            "--name",
            "board-cli",
            "--type",
            "tier-m",
            "--location",
            "zone-c",
            "--image",
            "img-99",
            "--ssh-key",
            str(key),
            "--admin-ip",
            "8.8.8.8",
        ],
        env={
            **base_env,
            "BOARD_VPS_PROVIDER": "neutral",
            "BOARD_VPS_SIZE": "tier-s",
            "BOARD_VPS_LOCATIONS": "zone-a",
            "BOARD_VPS_IMAGE": "img-42",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert via_cli.returncode == 0, via_cli.stderr
    logged = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert logged == [
        ["create", "board-env", "tier-s", "zone-a", "img-42"],
        ["create", "board-cli", "tier-m", "zone-c", "img-99"],
    ]

    # 4. Partial adapters and self-references fail closed with clear contract errors.
    for script, args, provider, expected in (
        ("create_board_server.py", ["--ssh-key", str(key), "--admin-ip", "8.8.8.8"], "incomplete", "is missing"),
        ("create_board_server.py", ["--ssh-key", str(key), "--admin-ip", "8.8.8.8"], "create_board_server", "no adapter file"),
        ("server_lifecycle.py", ["delete", "--name", "board-1"], "incomplete", "is missing"),
        ("server_lifecycle.py", ["delete", "--name", "board-1"], "server_lifecycle", "no adapter file"),
    ):
        bad = subprocess.run(
            [sys.executable, "-I", str(folder / script), *args],
            env={**base_env, "BOARD_VPS_PROVIDER": provider},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert bad.returncode != 0
        assert expected in bad.stderr, (script, provider, bad.stderr)

"""The Azure Container Apps package: template structure, scripts and the absence of secrets, without an Azure account."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "deploy/azure-container-apps"
BICEP = (PKG / "main.bicep").read_text(encoding="utf-8")
FILES = [p for p in PKG.iterdir() if p.is_file()]


def _params(text):
    return {m.group(1): m.group(2) for m in re.finditer(r"^param (\w+) (\w+)", text, re.M)}


def test_bicep_braces_and_brackets_balance():
    code = re.sub(r"//.*", "", re.sub(r"'(?:[^'\\]|\\.)*'", "''", BICEP))
    for a, b in ("{}", "[]", "()"):
        assert code.count(a) == code.count(b), (a, b)


def test_parameters_and_example_file_agree():
    params = _params(BICEP)
    assert {"boardImage", "ingressMode", "keyVaultName", "tailscaleAuthKeySecretUrl", "healthPath"} <= set(params)
    example = (PKG / "main.bicepparam.example").read_text(encoding="utf-8")
    assert example.startswith("using './main.bicep'")
    for name in re.findall(r"^param (\w+) =", example, re.M):
        assert name in params, name
    assert re.search(r"^param boardImage string$", BICEP, re.M), "the image has no default: the caller names it"


def test_ingress_modes_and_probes():
    assert "@allowed(['external', 'tailscale'])" in BICEP
    assert "allowInsecure: false" in BICEP
    for kind in ("Startup", "Readiness", "Liveness"):
        assert f"type: '{kind}'" in BICEP
    assert "param healthPath string = '/api/health'" in BICEP
    assert BICEP.count("path: healthPath") == 3
    assert "minReplicas: 1, maxReplicas: 1" in BICEP


def test_data_volume_is_an_azure_files_share_at_data():
    assert "storageType: 'AzureFile'" in BICEP
    assert "mountPath: '/data'" in BICEP
    assert "name: 'BOARD_DATA', value: '/data'" in BICEP
    assert "accessMode: 'ReadWrite'" in BICEP


def test_managed_identity_reads_key_vault():
    assert "Microsoft.ManagedIdentity/userAssignedIdentities" in BICEP
    assert "type: 'UserAssigned'" in BICEP
    assert "4633458b-17de-408a-b874-0445c86b69e6" in BICEP        # Key Vault Secrets User, a public built-in role
    assert re.search(r"keyVaultUrl: tailscaleAuthKeySecretUrl\s+identity: identity\.id", BICEP)
    assert "name: 'AZURE_CLIENT_ID'" in BICEP


def test_no_secrets_or_personal_identifiers():
    guid = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
    allowed = {"4633458b-17de-408a-b874-0445c86b69e6"}
    bad = [r"AccountKey=", r"SharedAccessSignature", r"sig=", r"password\s*[:=]\s*'[^']", r"tskey-", r"/subscriptions/[0-9a-f]",
           r"/home/|C:\\Users|/Users/", r"Co-Authored-By|Claude-Session|Generated (with|by)"]
    for path in FILES:
        text = path.read_text(encoding="utf-8")
        assert set(guid.findall(text)) <= allowed, path.name
        for pattern in bad:
            assert not re.search(pattern, text, re.I), (path.name, pattern)
    assert not re.search(r"@param\w*\s+\w+\s*=\s*'[A-Za-z0-9+/]{40,}", BICEP)
    assert "listKeys()" in BICEP                                   # the storage key comes from the platform, not from a file


def test_no_hardcoded_location():
    assert "location string = resourceGroup().location" in BICEP
    assert not re.search(r"\b(westeurope|germanywestcentral|eastus\w*)\b", "".join(p.read_text(encoding="utf-8") for p in FILES), re.I)


def test_shell_script_is_valid_and_strict():
    sh = PKG / "deploy.sh"
    assert sh.stat().st_mode & 0o111
    assert "set -euo pipefail" in sh.read_text(encoding="utf-8")
    bash = shutil.which("bash")
    if bash:
        done = subprocess.run([bash, "-n", str(sh)], capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr


def test_shell_script_refuses_without_an_image():
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("no bash")
    done = subprocess.run([bash, str(PKG / "deploy.sh")], capture_output=True, text=True, timeout=30,
                          env={"PATH": "/usr/bin:/bin"})
    assert done.returncode != 0 and "BOARD_IMAGE" in done.stderr


def test_powershell_script_names_the_same_inputs():
    ps = (PKG / "deploy.ps1").read_text(encoding="utf-8")
    sh = (PKG / "deploy.sh").read_text(encoding="utf-8")
    assert "$ErrorActionPreference = 'Stop'" in ps
    for var in ("BOARD_IMAGE", "BOARD_RESOURCE_GROUP", "BOARD_KEY_VAULT", "BOARD_TS_SECRET_URL", "BOARD_TAILNET_HOST", "BOARD_TAILNET_USERS"):
        assert var in ps and var in sh, var


def test_bicep_compiles_when_the_cli_is_present():
    bicep = shutil.which("bicep")
    if not bicep:
        pytest.skip("no bicep CLI")
    done = subprocess.run([bicep, "build", str(PKG / "main.bicep"), "--stdout"], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr

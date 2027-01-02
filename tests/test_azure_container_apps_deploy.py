"""The Azure Container Apps OpenTofu package: HCL structure, scripts and the absence of secrets, without an Azure account."""
import http.server
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "deploy/azure-container-apps"
TF = {p.name: p.read_text(encoding="utf-8") for p in PKG.glob("*.tf")}
ALL = "\n".join(TF.values())
FILES = [p for p in PKG.iterdir() if p.is_file()]


def test_the_package_is_opentofu_only():
    assert set(TF) == {"main.tf", "variables.tf", "outputs.tf", "versions.tf"}
    assert not list(PKG.glob("*.bicep*")) and "bicep" not in ALL.lower()
    assert 'source  = "hashicorp/azurerm"' in TF["versions.tf"]


def test_hcl_braces_brackets_and_quotes_balance():
    for name, text in TF.items():
        code = re.sub(r"#.*", "", re.sub(r'"(?:[^"\\]|\\.)*"', '""', text))
        for a, b in ("{}", "[]", "()"):
            assert code.count(a) == code.count(b), (name, a, b)


def test_variables_example_and_scripts_agree():
    declared = set(re.findall(r'^variable "(\w+)"', TF["variables.tf"], re.M))
    assert {"board_image", "ingress_mode", "key_vault_name", "tailscale_authkey_secret_id", "health_path"} <= declared
    example = (PKG / "terraform.tfvars.example").read_text(encoding="utf-8")
    for name in re.findall(r"^(\w+)\s*=", example, re.M):
        assert name in declared, name
    for script in ("deploy.sh", "deploy.ps1"):
        for name in re.findall(r"(?:-var\"? \"?|-var\", \")(\w+)=", (PKG / script).read_text(encoding="utf-8")):
            assert name in declared, (script, name)
    image = re.search(r'variable "board_image" \{.*?\n\}', TF["variables.tf"], re.S).group(0)
    assert "default" not in image, "the image has no default: the caller names it"


def test_ingress_modes_and_probes():
    assert 'contains(["external", "tailscale"], var.ingress_mode)' in ALL
    assert "allow_insecure_connections = false" in ALL
    for kind in ("startup_probe", "readiness_probe", "liveness_probe"):
        assert f"{kind} {{" in ALL
    assert ALL.count("path                    = var.health_path") == 3
    assert ALL.count("port                    = 8081") == 3
    assert 'default     = "/healthz"' in ALL
    assert 'file("${path.module}/healthz.py")' in ALL
    assert "termination_grace_period_seconds = 30" in ALL
    assert re.search(r'name\s*=\s*"BOARD_STOP_DRAIN_S"\s+value\s*=\s*"25"', ALL)
    assert "min_replicas = 1" in ALL and "max_replicas = 1" in ALL


def test_data_volume_is_an_azure_files_share_at_data():
    assert 'storage_type = "AzureFile"' in ALL
    assert 'path = "/data"' in ALL
    assert re.search(r'name\s+= "BOARD_DATA"\s+value = "/data"', ALL)
    assert 'access_mode                  = "ReadWrite"' in ALL


def test_managed_identity_reads_key_vault():
    assert 'resource "azurerm_user_assigned_identity" "board"' in ALL
    assert 'type         = "UserAssigned"' in ALL
    assert 'role_definition_name = "Key Vault Secrets User"' in ALL
    assert re.search(r"key_vault_secret_id = var\.tailscale_authkey_secret_id\s+identity\s+= azurerm_user_assigned_identity\.board\.id", ALL)
    assert 'name  = "AZURE_CLIENT_ID"' in ALL


def test_no_secrets_or_personal_identifiers():
    bad = [r"AccountKey=", r"SharedAccessSignature", r"sig=", r"tskey-", r"/subscriptions/[0-9a-f]", r"subscription_id\s*=",
           r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", r"/home/|C:\\Users|/Users/",
           r"Co-Authored-By|Claude-Session|Generated (with|by)", r"access_key\s*=\s*\""]
    for path in FILES:
        text = path.read_text(encoding="utf-8")
        for pattern in bad:
            assert not re.search(pattern, text, re.I), (path.name, pattern)
    assert "primary_access_key" in ALL                              # the storage key comes from the resource, not from a file


def test_no_hardcoded_location():
    assert "data.azurerm_resource_group.this.location" in ALL
    assert not re.search(r"\b(westeurope|germanywestcentral|eastus\w*)\b", "".join(p.read_text(encoding="utf-8") for p in FILES), re.I)


def test_shell_script_is_valid_and_strict():
    sh = PKG / "deploy.sh"
    assert sh.stat().st_mode & 0o111
    text = sh.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    assert text.index("init") < text.index("plan") < text.index("apply")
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
    for var in ("BOARD_IMAGE", "BOARD_RESOURCE_GROUP", "BOARD_KEY_VAULT", "BOARD_TS_SECRET_ID", "BOARD_TAILNET_HOST", "BOARD_TAILNET_USERS"):
        assert var in ps and var in sh, var


def test_tofu_fmt_and_validate_when_the_cli_is_present():
    tofu = shutil.which("tofu")
    if not tofu:
        pytest.skip("no tofu CLI")
    fmt = subprocess.run([tofu, "fmt", "-check", "-diff", str(PKG)], capture_output=True, text=True, timeout=60)
    assert fmt.returncode == 0, fmt.stdout
    with tempfile.TemporaryDirectory() as tmp:
        for name in (*TF, "healthz.py"):
            shutil.copy(PKG / name, tmp)
        init = subprocess.run([tofu, "init", "-backend=false", "-input=false"], cwd=tmp, capture_output=True, text=True, timeout=300)
        if init.returncode != 0:
            pytest.skip("the azurerm provider cannot be installed here")
        done = subprocess.run([tofu, "validate"], cwd=tmp, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stdout + done.stderr


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _FakeBoard(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.path == "/api/health" and self.headers.get("Host") == "127.0.0.1:7820"
        self.send_response(200 if ok else 403)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


def _get(port, path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as answer:
            return answer.status
    except urllib.error.HTTPError as exc:
        return exc.code


def test_healthz_follows_the_board_and_fails_when_it_is_unavailable():
    board_port, health_port = _free_port(), _free_port()
    board = http.server.ThreadingHTTPServer(("127.0.0.1", board_port), _FakeBoard)
    threading.Thread(target=board.serve_forever, daemon=True).start()
    env = {**os.environ, "HEALTH_PORT": str(health_port), "BOARD_HEALTH_URL": f"http://127.0.0.1:{board_port}/api/health"}
    proc = subprocess.Popen([sys.executable, "-I", str(PKG / "healthz.py")], env=env)
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", health_port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        assert _get(health_port, "/healthz") == 200
        assert _get(health_port, "/other") == 404
        board.shutdown()
        board.server_close()
        assert _get(health_port, "/healthz") == 503      # the board is gone: the probes fail
    finally:
        proc.terminate()
        proc.wait(timeout=10)

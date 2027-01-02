"""The Azure Container Apps OpenTofu package: HCL structure, scripts and the absence of secrets, without an Azure account."""
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from board import config

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "deploy/azure-container-apps"
TF = {p.name: p.read_text(encoding="utf-8") for p in PKG.glob("*.tf")}
ALL = "\n".join(TF.values())
FILES = [ROOT / name for name in subprocess.check_output(
    ["git", *config.GIT_SAFE, "ls-files", "--", "deploy/azure-container-apps"], cwd=ROOT, text=True,
).splitlines()]


def test_the_package_is_opentofu_only():
    assert set(TF) == {"main.tf", "variables.tf", "outputs.tf", "versions.tf"}
    assert not any(".bicep" in p.name.lower() for p in FILES) and "bicep" not in ALL.lower()
    assert 'source  = "hashicorp/azurerm"' in TF["versions.tf"]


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


def _container(name):
    """The text of one container block of main.tf (from its opening line up to the next container block)."""
    blocks = re.split(r'\n    (?:container \{|dynamic "container" \{)', TF["main.tf"])
    found = [b for b in blocks if re.search(rf'^\s+name\s+= "{name}"$', b, re.M)]
    assert len(found) == 1, name
    return found[0]


def test_ingress_modes_and_probes():
    assert 'contains(["external", "tailscale"], var.ingress_mode)' in ALL
    assert "allow_insecure_connections = false" in ALL
    board, health = _container("board"), _container("health")
    for kind in ("startup_probe", "readiness_probe", "liveness_probe"):
        assert f"{kind} {{" in board, kind            # a failing liveness probe restarts the board, not the health sidecar
        assert f"{kind} {{" not in health, kind
    assert board.count("path                    = var.health_path") == 3
    assert board.count("port                    = 8081") == 3
    assert 'default     = "/healthz"' in ALL
    assert 'file("${path.module}/healthz.py")' in health
    assert "min_replicas = 1" in ALL and "max_replicas = 1" in ALL


def test_no_relay_forwards_outside_traffic_to_the_loopback_listener():
    assert "socat" not in ALL and "relay" not in ALL and "8080" not in ALL
    assert "target_port                = 7820" in ALL
    assert 'bind_host = local.tailscale ? "127.0.0.1" : "0.0.0.0"' in ALL
    board = _container("board")
    assert re.search(r'name\s+= "BOARD_BIND_HOST"\s+value = local\.bind_host', board)
    assert re.search(r'name\s+= "BOARD_MOBILE_BEARER_TOKEN"\s+secret_name = "mobile-bearer"', board)



def test_data_volume_is_an_azure_files_share_at_data():
    assert 'storage_type  = "AzureFile"' in ALL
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
    if os.name == "posix":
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
        assert not os.environ.get("BOARD_TOFU_PLUGIN_DIR"), "provider mirror configured without OpenTofu"
        pytest.skip("no tofu CLI")
    fmt = subprocess.run([tofu, "fmt", "-recursive", "-check", "-diff", str(PKG)], capture_output=True, text=True, timeout=60)
    assert fmt.returncode == 0, fmt.stdout
    with tempfile.TemporaryDirectory() as tmp:
        for name in (*TF, "healthz.py"):
            shutil.copy(PKG / name, tmp)
        # BOARD_TOFU_PLUGIN_DIR: a local provider mirror, for a network that cannot reach the registry
        plugins = ["-plugin-dir=" + os.environ["BOARD_TOFU_PLUGIN_DIR"]] if os.environ.get("BOARD_TOFU_PLUGIN_DIR") else []
        init = subprocess.run([tofu, "init", "-backend=false", "-input=false", *plugins], cwd=tmp, capture_output=True,
                              text=True, timeout=300)
        assert init.returncode == 0, init.stdout + init.stderr
        done = subprocess.run([tofu, "validate"], cwd=tmp, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stdout + done.stderr
        shutil.copytree(PKG / "tests", Path(tmp) / "tests")    # both ingress modes, planned against a mocked provider
        done = subprocess.run([tofu, "test", "-no-color"], cwd=tmp, capture_output=True, text=True, timeout=300)
        summary = re.search(r"Success! ([1-9][0-9]*) passed, 0 failed\.", done.stdout)
        assert done.returncode == 0 and summary, done.stdout + done.stderr
        planned = sum(len(re.findall(r'^run "', f.read_text(encoding="utf-8"), re.M)) for f in (PKG / "tests").glob("*.tftest.hcl"))
        assert int(summary[1]) == planned
        if receipt := os.environ.get("BOARD_TOFU_RECEIPT"):
            Path(receipt).write_text(f"OpenTofu fmt and validate passed. Mock-provider plans: {summary[0]}\n", encoding="utf-8")


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open      # local sockets: never through a proxy


def _get(port, path, host="127.0.0.1"):
    try:
        with OPEN(f"http://{host}:{port}{path}", timeout=5) as answer:
            return answer.status
    except urllib.error.HTTPError as exc:
        return exc.code


def _wait_for(port, proc=None, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            if proc is not None and proc.poll() is not None:
                pytest.fail("the process exited at start")
            time.sleep(0.2)
    pytest.fail(f"nothing answered on port {port}")


def _start_board(bind_host, **extra):
    """The real server process with the environment the image and main.tf give it (data folder, bind host, port)."""
    data = tempfile.mkdtemp(prefix="board-aca-")
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(BOARD_PORT=str(port), BOARD_BIND_HOST=bind_host, BOARD_DATA_DIR=data, BOARD_NO_BROWSER="1",
               BOARD_SELF_UPDATE="0", BOARD_DOTENV="0", BOARD_CLEANUP="0", **extra)
    proc = subprocess.Popen([sys.executable, "-I", "server.py"], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _wait_for(port, proc)
    for _ in range(150):                                 # listening is not serving yet: wait for the real answer
        if _get(port, "/healthz") == 200:
            break
        time.sleep(0.2)
    return proc, port, data


def _stop(proc, data):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    shutil.rmtree(data, ignore_errors=True)


def test_healthz_follows_the_real_board_on_any_port_and_fails_when_it_stops():
    proc, board_port, data = _start_board("127.0.0.1")          # tailscale mode: loopback only
    health_port = _free_port()
    env = {**os.environ, "HEALTH_PORT": str(health_port), "BOARD_HEALTH_URL": f"http://127.0.0.1:{board_port}/api/health"}
    health = subprocess.Popen([sys.executable, "-I", str(PKG / "healthz.py")], env=env)
    try:
        _wait_for(health_port, health)
        assert _get(health_port, "/healthz") == 200      # the Host header follows BOARD_HEALTH_URL, so the board answers
        assert _get(health_port, "/healthz?probe=1") == 200
        assert _get(health_port, "/other") == 404
        _stop(proc, data)
        assert _get(health_port, "/healthz") == 503      # the board is gone: the probes fail and liveness restarts it
    finally:
        _stop(proc, data)
        health.terminate()
        health.wait(timeout=10)


def test_managed_vault_refuses_other_vaults_and_never_uses_controller_login(monkeypatch):
    from board.keyhole import SecretResolutionError, SecretResolver

    monkeypatch.setenv("BOARD_MANAGED_VAULT", "deployment")
    monkeypatch.delenv("IDENTITY_HEADER", raising=False)
    resolver = SecretResolver()
    with pytest.raises(SecretResolutionError, match="outside the managed vault"):
        resolver.resolve("akv://another/sample")
    with pytest.raises(SecretResolutionError, match="identity configuration is incomplete"):
        resolver.resolve("akv://Deployment/sample")
    monkeypatch.setenv("BOARD_MANAGED_VAULT", "")
    with pytest.raises(SecretResolutionError, match="outside the managed vault"):
        SecretResolver().resolve("akv://deployment/sample")


def test_deploy_requires_vault_before_running_tofu():
    shell = shutil.which("bash")
    if not shell:
        pytest.skip("no bash")
    done = subprocess.run([shell, str(PKG / "deploy.sh")], env={"BOARD_IMAGE": "example/board:test", "PATH": "/usr/bin:/bin"},
                          capture_output=True, text=True, timeout=10)
    assert done.returncode != 0 and "BOARD_KEY_VAULT" in done.stderr


def test_powershell_requires_vault_before_running_tofu():
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        pytest.skip("PowerShell unavailable")
    env = {**os.environ, "BOARD_IMAGE": "example/board:test"}
    env.pop("BOARD_KEY_VAULT", None)
    done = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-File", str(PKG / "deploy.ps1")],
                          env=env, capture_output=True, text=True, timeout=20)
    assert done.returncode != 0 and "BOARD_KEY_VAULT" in done.stderr


def test_managed_vault_sdk_contract_and_error_redaction(monkeypatch):
    from board import fleet_secrets
    from board.keyhole import SecretResolver
    from board.managed_vault import ManagedVault

    # Exercise the optional SDK boundary without a tenant, token, or outbound request.
    events = []

    class Credential:
        def __init__(self, *, client_id):
            events.append(client_id)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            events.append("credential closed")

    class Client:
        def __init__(self, *, vault_url, credential, **kwargs):
            events.append((vault_url, isinstance(credential, Credential)))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            events.append("client closed")

        def get_secret(self, name):
            events.append(name)
            if name == "unavailable":
                raise RuntimeError("private response body")
            return SimpleNamespace(value="synthetic result")

    monkeypatch.setitem(sys.modules, "azure.identity", SimpleNamespace(ManagedIdentityCredential=Credential))
    monkeypatch.setitem(sys.modules, "azure.keyvault.secrets", SimpleNamespace(SecretClient=Client))
    for k, v in {"BOARD_MANAGED_VAULT": "sample", "AZURE_CLIENT_ID": "assigned-id",
                 "IDENTITY_ENDPOINT": "http://localhost", "IDENTITY_HEADER": "unused"}.items():
        monkeypatch.setenv(k, v)
    secret = SecretResolver().resolve("akv://Sample/reference")
    assert isinstance(secret, fleet_secrets.Secret) and secret.reveal() == "synthetic result"
    assert "synthetic result" not in repr(secret)
    assert events == ["assigned-id", ("https://sample.vault.azure.net", True), "reference", "client closed", "credential closed"]
    with pytest.raises(fleet_secrets.FleetSecretsError) as error:
        ManagedVault("sample").get("unavailable")
    assert str(error.value) == "managed vault lookup failed (RuntimeError)"
    assert error.value.__suppress_context__
    assert events[-3:] == ["unavailable", "client closed", "credential closed"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux sidecar process")
@pytest.mark.parametrize(("ready_after", "expected", "attempts"), [(2, 0, 3), (99, 1, 30)])
def test_serve_uses_daemon_socket_and_bounds_startup(tmp_path, ready_after, expected, attempts):
    block = _container("tailscale")
    script = block.split("<<-SH", 1)[1].split("\n        SH", 1)[0]
    socket_path = re.search(r'name\s+= "TS_SOCKET"\s+value = "([^"]+)"', block)[1]
    # Run the actual shell entrypoint with local commands that model a daemon joining late or never.
    for name, body in {
        "containerboot": 'while [ ! -f ready ]; do /bin/sleep 0.02; done',
        "sleep": "exit 0",
        "tailscale": """echo "$*" >> calls
            [ "$(wc -l < calls)" -gt "$READY_AFTER" ] || exit 1
            touch ready""",
    }.items():
        path = tmp_path / name
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o700)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "TS_SOCKET": socket_path, "READY_AFTER": str(ready_after)}
    result = subprocess.run(["/bin/sh", "-c", script], cwd=tmp_path, env=env, timeout=15)
    assert result.returncode == expected
    assert (tmp_path / "calls").read_text().splitlines() == [
        "--socket=/tmp/tailscaled.sock serve --yes --bg http://127.0.0.1:7820"
    ] * attempts

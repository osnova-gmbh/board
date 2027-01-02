"""The Azure Container Apps OpenTofu package: HCL structure, scripts and the absence of secrets, without an Azure account."""
import http.client
import json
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
FILES = [p for p in PKG.rglob("*") if p.is_file() and ".terraform" not in p.parts]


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
    assert 'var.ingress_mode != "external" || can(regex("^https://${lower(var.key_vault_name)}[.]vault[.]azure[.]net/secrets/' in TF["variables.tf"]


def test_data_volume_is_an_azure_files_share_at_data():
    assert 'storage_type  = "AzureFile"' in ALL
    assert 'path = "/data"' in ALL
    assert re.search(r'name\s+= "BOARD_DATA"\s+value = "/data"', ALL)
    assert 'access_mode                  = "ReadWrite"' in ALL


def test_the_share_is_mounted_for_the_rootless_image_user():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    uid = re.search(r"useradd [^\n]*--uid (\d+)[^\n]* board", dockerfile).group(1)
    assert re.search(r"(?m)^USER board$", dockerfile)
    assert f"board_uid = {uid}" in TF["main.tf"]       # the image's user owns the share; nobody else may read it
    assert 'mount_options = "uid=${local.board_uid},dir_mode=0700,file_mode=0600"' in TF["main.tf"]


def test_versions_match_what_the_configuration_needs():
    # validations that refer to other variables (ingress_mode) fail to parse before OpenTofu 1.9
    assert re.search(r"var\.ingress_mode != \"tailscale\" \|\|", TF["variables.tf"])
    assert 'required_version = ">= 1.9.0"' in TF["versions.tf"]
    assert 'version = "~> 4.55"' in TF["versions.tf"]


def test_federation_node_wiring_stays_on_the_tailnet():
    board, tail = _container("board"), TF["main.tf"].split('name    = "tailscale"', 1)[1]
    assert "federation_port = 7822" in TF["main.tf"]
    assert 'BOARD_REMOTE_HOST = "127.0.0.1"' in board and "BOARD_REMOTE_PORT = tostring(local.federation_port)" in board
    assert "tailscale serve --bg --https=8443 http://127.0.0.1:$FEDERATION_PORT" in tail
    assert "sleep 20" not in tail                     # serve is retried until tailscaled answers, not after a guess
    assert '!var.federation_node || var.ingress_mode == "tailscale"' in TF["variables.tf"]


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
        # BOARD_TOFU_PLUGIN_DIR: a local provider mirror, for a network that cannot reach the registry
        plugins = ["-plugin-dir=" + os.environ["BOARD_TOFU_PLUGIN_DIR"]] if os.environ.get("BOARD_TOFU_PLUGIN_DIR") else []
        init = subprocess.run([tofu, "init", "-backend=false", "-input=false", *plugins], cwd=tmp, capture_output=True,
                              text=True, timeout=300)
        if init.returncode != 0:
            pytest.skip("the azurerm provider cannot be installed here")
        done = subprocess.run([tofu, "validate"], cwd=tmp, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stdout + done.stderr
        shutil.copytree(PKG / "tests", Path(tmp) / "tests")    # both ingress modes, planned against a mocked provider
        done = subprocess.run([tofu, "test", "-no-color"], cwd=tmp, capture_output=True, text=True, timeout=300)
        assert done.returncode == 0 and "16 passed, 0 failed" in done.stdout, done.stdout + done.stderr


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
               BOARD_SELF_UPDATE="0", BOARD_DOTENV="0", BOARD_CLEANUP="0")
    env.update(extra)                                    # a caller's own data folder or federation settings win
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


def _outside_address():
    """This host's non-loopback address (where a packet to the outside leaves from), or None."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
        except OSError:
            return None
    return None if address.startswith("127.") else address


@pytest.mark.skipif(sys.platform == "win32", reason="the container is linux")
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


def _relay(listen, target_port):
    """What the removed socat sidecar did: every connection to `listen` is forwarded to 127.0.0.1:<target_port>."""
    server = socket.create_server(listen)

    def pipe(a, b):
        try:
            while data := a.recv(65536):
                b.sendall(data)
        except OSError:
            pass
        finally:
            try:
                b.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def accept():
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            upstream = socket.create_connection(("127.0.0.1", target_port))
            threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
            threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return server


def _request(address, port, path, headers):
    conn = http.client.HTTPConnection(address, port, timeout=10)
    try:
        conn.request("GET", path, headers=headers)
        answer = conn.getresponse()
        answer.read()
        return answer.status, answer.getheader("Set-Cookie") or ""
    finally:
        conn.close()


@pytest.mark.skipif(sys.platform == "win32", reason="the container is linux")
def test_a_loopback_relay_would_hand_the_owner_cookie_to_a_forged_host_so_external_mode_goes_straight_to_the_board():
    outside = _outside_address()
    if not outside:
        pytest.skip("no non-loopback address to call from")
    # Why main.tf has no relay: through one, an outside caller is a loopback caller and a forged Host is all it takes.
    proc, port, data = _start_board("127.0.0.1")
    relay_port = _free_port()
    relay = _relay((outside, relay_port), port)
    try:
        assert _request(outside, relay_port, "/", {"Host": "board.example.test"})[0] == 403   # the platform's name: refused
        forged = f"127.0.0.1:{port}"
        status, cookie = _request(outside, relay_port, "/", {"Host": forged})
        assert status == 303 and cookie, "the relayed caller got the owner's sign-in cookie"
        assert _request(outside, relay_port, "/api/state", {"Host": forged, "Cookie": cookie.split(";")[0]})[0] == 200
    finally:
        relay.close()
        _stop(proc, data)
    # What external mode does instead: the board listens where the ingress connects, so every caller is an outside
    # peer that must present the mobile credentials, whatever Host it sends, and no cookie is handed out.
    proc, port, data = _start_board("0.0.0.0", BOARD_MOBILE_BEARER_TOKEN="b" * 32)  # noqa: S104
    try:
        for host in ("board.example.test", f"127.0.0.1:{port}"):
            status, cookie = _request(outside, port, "/", {"Host": host})
            assert status == 401 and not cookie, (host, status)
            assert _request(outside, port, "/api/state", {"Host": host, "Cookie": "board=forged"})[0] == 401
        assert _get(port, "/healthz", host=outside) == 200      # the container probe needs no credentials
    finally:
        _stop(proc, data)


def _signed_health(port, header):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", "/remote/v1/health", headers={"X-Board-Federation": header} if header else {})
        answer = conn.getresponse()
        return answer.status, json.loads(answer.read() or b"{}")
    finally:
        conn.close()


def _listening(port):
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _node_data(federation):
    """A data folder as a first start in the container leaves it, with the owner's federation section."""
    data = Path(tempfile.mkdtemp(prefix="board-aca-node-"))
    settings = json.loads((ROOT / "board-settings.example.json").read_text(encoding="utf-8"))
    settings["federation"] = federation
    (data / "board-settings.json").write_text(json.dumps(settings), encoding="utf-8")
    return data


@pytest.mark.skipif(sys.platform == "win32", reason="the container is linux")
def test_the_master_reaches_a_node_through_the_listener_main_tf_configures():
    from board.federation_crypto import generate_keypair, sign_request
    master_kid, master_key, master_pub = generate_keypair(issuer="main")
    _, node_key, _ = generate_keypair(issuer="board-4")
    data = _node_data({"mode": "node", "board_id": "board-4", "trusted_keys": [
        {"key_id": master_kid, "issuer_board": "main", "public_key_b64": master_pub, "role": "master"}]})
    (data / "runtime").mkdir()
    (data / "runtime" / "federation-keys.json").write_text(json.dumps({"node_private_key_b64": node_key}), encoding="utf-8")
    fed_port = _free_port()                                          # main.tf: 7822; any free port here
    proc, _port, tmp = _start_board("127.0.0.1", BOARD_DATA_DIR=str(data), BOARD_REMOTE_HOST="127.0.0.1",
                                    BOARD_REMOTE_PORT=str(fed_port))
    try:
        for _ in range(150):
            if _listening(fed_port):
                break
            time.sleep(0.2)
        sign = lambda key, kid, board: sign_request(key, kid, board, "GET", "/remote/v1/health", b"")
        status, body = _signed_health(fed_port, sign(master_key, master_kid, "board-4"))
        assert status == 200 and body["board_id"] == "board-4" and body["receipt_signature"].startswith("v3.board-4.")
        assert _signed_health(fed_port, "")[0] == 401
        other_kid, other_key, _ = generate_keypair(issuer="main")
        assert _signed_health(fed_port, sign(other_key, other_kid, "board-4"))[0] == 401
        assert _signed_health(fed_port, sign(master_key, master_kid, "board-9"))[0] == 401
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:   # loopback only: not on the replica's address
            probe.connect(("192.0.2.1", 9))
            outside = probe.getsockname()[0]
        if not outside.startswith("127."):
            with socket.socket() as sock:
                assert sock.connect_ex((outside, fed_port)) != 0
    finally:
        _stop(proc, tmp)
        shutil.rmtree(data, ignore_errors=True)


@pytest.mark.skipif(sys.platform == "win32", reason="the container is linux")
def test_federation_stays_off_until_the_settings_say_node_whatever_the_environment_says():
    data = _node_data({"mode": "off", "enabled": False})             # the example settings a first start copies
    fed_port = _free_port()
    proc, _port, tmp = _start_board("127.0.0.1", BOARD_DATA_DIR=str(data), BOARD_FEDERATION_ENABLED="1",
                                    BOARD_FEDERATION_ROLE="node", BOARD_REMOTE_PORT=str(fed_port))
    try:
        time.sleep(2)
        assert not _listening(fed_port)
    finally:
        _stop(proc, tmp)
        shutil.rmtree(data, ignore_errors=True)


def test_akv_references_fail_closed_without_the_azure_cli_the_image_lacks():
    # The image installs no Azure CLI; the board's akv:// resolver needs it, so a reference must fail closed, not leak.
    empty = Path(tempfile.mkdtemp(prefix="board-aca-nocli-"))
    data = Path(tempfile.mkdtemp(prefix="board-aca-nocli-data-"))
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(PATH=str(empty), BOARD_DATA=str(data), BOARD_DOTENV="0", AZURE_CLIENT_ID="placeholder")
    code = ("from board import keyhole\n"
            "try:\n    keyhole.SecretResolver().resolve('akv://boardvault/mobile-bearer'); print('RESOLVED')\n"
            "except keyhole.SecretResolutionError as e:\n    print('REFUSED', e)\n")
    try:
        done = subprocess.run([sys.executable, "-I", "-c", code], cwd=ROOT, env=env, capture_output=True, text=True,
                              timeout=60)
    finally:
        shutil.rmtree(empty, ignore_errors=True)
        shutil.rmtree(data, ignore_errors=True)
    assert done.stdout.startswith("REFUSED "), done.stdout + done.stderr
    assert "Azure CLI" in done.stdout and "RESOLVED" not in done.stdout
    assert "apt-get install" in (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "azure-cli" not in (ROOT / "Dockerfile").read_text(encoding="utf-8")

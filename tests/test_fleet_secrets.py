"""Credentials pushed to fleet machines from a vault (board/fleet_secrets.py, scripts/fleet_secrets.py).

The real command runs as a process against stand-ins for `az` and `ssh` (tests/fixtures/fleet_secrets) that record
every call. The ssh stand-in runs the remote shell command for real, with the machine's paths moved into a temporary
folder, so the files, their modes and their contents are what a machine would get. No vault is read and no machine
is reached."""
import json
import logging
import os
import pathlib
import shutil
import stat
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "fleet_secrets"
sys.path.insert(0, str(ROOT))
from board import fleet_secrets as fs

pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("sh") is None,
                                reason="the ssh stand-in runs the remote command with a POSIX sh, as a Linux machine does")

HOST = "board-3.tail0000.ts.net"
GITHUB = "github_pat_11AAAAFAKEgithubTOKENvalue0123456789"
CLAUDE = "sk-ant-oat01-FAKEclaudeTOKEN-abcdefghijklmnop"
CODEX_REFRESH = "rt-FAKEcodexREFRESHtoken-9876543210"
CODEX = json.dumps({"OPENAI_API_KEY": None, "tokens": {"access_token": "at-FAKEcodexACCESS-0001", "refresh_token": CODEX_REFRESH}})
VALUES = [GITHUB, CLAUDE, CODEX_REFRESH, "at-FAKEcodexACCESS-0001"]


@pytest.fixture
def rig(tmp_path):
    """A controller with its settings, a stand-in vault, and a machine folder."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.jsonl"
    for tool in ("chown", "systemctl"):
        p = bin_dir / tool
        p.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "{{\\"tool\\": \\"{tool}\\", \\"args\\": \\"$*\\"}}" >> "$FAKE_LOG"\n')
        p.chmod(0o755)
    vault = tmp_path / "vault.json"
    vault.write_text(json.dumps({"name": "fleet-kv", "secrets": {
        "github-token": GITHUB, "claude-token-board-3": CLAUDE, "codex-auth-board-3": CODEX}}))
    settings = tmp_path / "board-settings.json"
    settings.write_text(json.dumps({"fleet": {"vault": "fleet-kv"}}))
    env = dict(os.environ, BOARD_SETTINGS=str(settings), BOARD_DATA=str(tmp_path / "data"), BOARD_DOTENV="0",
               FAKE_LOG=str(log), FAKE_VAULT=str(vault), FAKE_ROOT=str(tmp_path / "machines"), FAKE_BIN=str(bin_dir),
               BOARD_FLEET_AZ=json.dumps([sys.executable, "-I", str(FIXTURES / "fake_az.py")]),
               BOARD_FLEET_SSH=json.dumps([sys.executable, "-I", str(FIXTURES / "fake_ssh.py")]))

    class Rig:
        path = tmp_path
        machine = tmp_path / "machines" / HOST

        def run(self, *args, **extra):
            return subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "fleet_secrets.py"), *args],
                                  env={**env, **extra}, capture_output=True, text=True, timeout=120, check=False)

        def calls(self):
            return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

        def set_fleet(self, fleet):
            settings.write_text(json.dumps({"fleet": fleet}))

    return Rig()


def assert_no_value(text):
    for v in VALUES:
        assert v not in text


def mode(p):
    return stat.S_IMODE(p.stat().st_mode)


def test_push_writes_each_engine_file_mode_600_and_prints_no_value(rig):
    env_file = rig.machine / "etc/board/secrets.env"
    env_file.parent.mkdir(parents=True)
    env_file.write_text('BOARD_MOBILE_SECRET="kept"\nCLAUDE_CODE_OAUTH_TOKEN="old-token"\n')

    done = rig.run("push", "--host", HOST)

    assert done.returncode == 0, done.stderr
    assert_no_value(done.stdout + done.stderr)
    assert "<secret>" not in done.stdout  # nothing even came close to a value
    hosts = rig.machine / "home/board/.config/gh/hosts.yml"
    auth = rig.machine / "home/board/.codex/auth.json"
    for f in (hosts, env_file, auth):
        assert mode(f) == 0o600, f
        assert f"wrote {str(f).split(HOST)[1]}, mode 600" in done.stdout
    assert GITHUB in hosts.read_text()
    assert env_file.read_text() == f'BOARD_MOBILE_SECRET="kept"\nCLAUDE_CODE_OAUTH_TOKEN="{CLAUDE}"\n'
    assert json.loads(auth.read_text())["tokens"]["refresh_token"] == CODEX_REFRESH
    drop_in = rig.machine / "etc/systemd/system/board.service.d/fleet-secrets.conf"
    assert "EnvironmentFile=-/etc/board/secrets.env" in drop_in.read_text()
    assert not list(rig.machine.rglob(".fleet.*")), "no temporary file is left behind"

    calls = rig.calls()
    az = [c["argv"] for c in calls if c["tool"] == "az"]
    assert [a[a.index("--name") + 1] for a in az] == ["github-token", "claude-token-board-3", "codex-auth-board-3"]
    assert all(a[a.index("--vault-name") + 1] == "fleet-kv" for a in az)
    ssh = [c for c in calls if c["tool"] == "ssh"]
    assert all(c["argv"][-2] == HOST and "BatchMode=yes" in c["argv"] and "StrictHostKeyChecking=yes" in c["argv"]
               for c in ssh)
    assert_no_value(json.dumps(ssh))  # values went on stdin, never on a command line
    assert sum(c["stdin_bytes"] for c in ssh) > len(GITHUB) + len(CLAUDE)
    owners = [c["args"] for c in calls if c["tool"] == "chown"]
    assert "board:board" in owners[0] and "root:root" in owners[1]
    assert [c["args"] for c in calls if c["tool"] == "systemctl"] == ["daemon-reload"]
    assert "refresh timer off" in done.stdout
    for p in rig.path.rglob("*"):  # nothing on the controller's side kept a value, apart from the stand-ins' inputs
        if p.is_file() and rig.machine not in p.parents and p.name != "vault.json":
            assert_no_value(p.read_text(errors="replace"))


def test_missing_vault_setting_stops_before_anything_is_read(rig):
    rig.set_fleet({})
    done = rig.run("push", "--host", HOST)
    assert done.returncode == 2
    assert '"fleet": {"vault": "<Key Vault name>"}' in done.stderr
    assert "no default, so nothing was read or pushed" in done.stderr
    assert rig.calls() == []
    assert not rig.machine.exists()


def test_refresh_timer_is_installed_when_the_controller_has_an_address(rig):
    rig.set_fleet({"vault": "fleet-kv", "refresh_url": "http://controller.tail0000.ts.net:7830/fleet/v1"})
    done = rig.run("push", "--host", HOST)
    assert done.returncode == 0, done.stderr
    assert_no_value(done.stdout + done.stderr)
    timer = rig.machine / "etc/systemd/system/board-github-token.timer"
    assert "OnUnitActiveSec=45min" in timer.read_text()
    script = rig.machine / "usr/local/sbin/board-github-token-refresh"
    assert mode(script) == 0o755
    assert "github-token?host=board-3.tail0000.ts.net" in script.read_text()
    assert_no_value(script.read_text())
    assert "User=board" in (rig.machine / "etc/systemd/system/board-github-token.service").read_text()
    assert [c["args"] for c in rig.calls() if c["tool"] == "systemctl"] == [
        "daemon-reload", "enable --now board-github-token.timer"]


def test_refresh_writes_only_the_github_token(rig):
    done = rig.run("refresh", "--host", HOST)
    assert done.returncode == 0, done.stderr
    assert_no_value(done.stdout + done.stderr)
    assert mode(rig.machine / "home/board/.config/gh/hosts.yml") == 0o600
    assert not (rig.machine / "etc/board/secrets.env").exists()
    assert [c["argv"][c["argv"].index("--name") + 1] for c in rig.calls() if c["tool"] == "az"] == ["github-token"]


def test_machine_without_a_codex_copy_keeps_its_own_sign_in(rig):
    vault = json.loads((rig.path / "vault.json").read_text())
    del vault["secrets"]["codex-auth-board-3"]
    (rig.path / "vault.json").write_text(json.dumps(vault))
    done = rig.run("push", "--host", HOST)
    assert done.returncode == 0, done.stderr
    assert "codex-auth-board-3 is not in Key Vault fleet-kv" in done.stdout
    assert not (rig.machine / "home/board/.codex/auth.json").exists()


def test_a_missing_required_secret_or_no_sign_in_stops_that_host_without_values(rig):
    vault = json.loads((rig.path / "vault.json").read_text())
    del vault["secrets"]["claude-token-board-3"]
    (rig.path / "vault.json").write_text(json.dumps(vault))
    done = rig.run("push", "--host", HOST)
    assert done.returncode == 1
    assert "claude-token-board-3 is not in Key Vault fleet-kv" in done.stderr
    assert not any(c["tool"] == "ssh" for c in rig.calls()), "nothing is written before every value is read"
    assert_no_value(done.stdout + done.stderr)

    done = rig.run("push", "--host", HOST, FAKE_AZ_FAIL="1")
    assert done.returncode == 1
    assert "Please run 'az login'" in done.stderr


def test_a_machine_that_echoes_a_value_back_is_redacted(rig):
    done = rig.run("push", "--host", HOST, FAKE_SSH_ECHO="1")
    assert done.returncode == 1
    assert "could not write" in done.stdout and "<secret>" in done.stdout
    assert_no_value(done.stdout + done.stderr)


@pytest.mark.parametrize("host", ["-oProxyCommand=touch x", "board-3;reboot", "board 3", "", "a/../b"])
def test_a_host_that_is_not_a_tailnet_name_is_refused(rig, host):
    done = rig.run("push", "--host", host)
    assert done.returncode == 2
    assert "is not a tailnet host name" in done.stderr
    assert rig.calls() == []


def test_in_process_push_logs_and_prints_no_value(rig, capsys, caplog, monkeypatch):
    for k in ("FAKE_LOG", "FAKE_VAULT", "FAKE_ROOT", "FAKE_BIN"):
        monkeypatch.setenv(k, str({"FAKE_LOG": rig.path / "calls.jsonl", "FAKE_VAULT": rig.path / "vault.json",
                                   "FAKE_ROOT": rig.path / "machines", "FAKE_BIN": rig.path / "bin"}[k]))
    caplog.set_level(logging.DEBUG)
    settings = fs.fleet_settings({"vault": "fleet-kv"})
    source = fs.KeyVaultSource("fleet-kv", az=[sys.executable, "-I", str(FIXTURES / "fake_az.py")])
    secret = source.get("github-token")
    assert secret.reveal() == GITHUB
    assert str(secret) == repr(secret) == f"{secret}" == "<secret>"
    result = fs.push(source, settings, HOST, ssh=[sys.executable, "-I", str(FIXTURES / "fake_ssh.py")])
    assert result.ok
    out = capsys.readouterr()
    assert_no_value(out.out + out.err + caplog.text + "\n".join(result.lines))
    assert mode(rig.machine / "etc/board/secrets.env") == 0o600


def test_another_vault_source_drops_in_without_changing_push(rig, monkeypatch):
    """The seam for an OpenBao issuer: anything with name and get() works."""
    monkeypatch.setenv("FAKE_LOG", str(rig.path / "calls.jsonl"))
    monkeypatch.setenv("FAKE_ROOT", str(rig.path / "machines"))
    monkeypatch.setenv("FAKE_BIN", str(rig.path / "bin"))

    class Issuer:
        name = "issuer"

        def get(self, secret_name):
            if secret_name.startswith("codex"):
                raise fs.SecretNotFound(f"{secret_name} is not in issuer")
            return fs.Secret({"github-token": GITHUB}.get(secret_name, CLAUDE))

    said = []
    result = fs.push(Issuer(), fs.fleet_settings({"vault": "unused"}), HOST,
                     ssh=[sys.executable, "-I", str(FIXTURES / "fake_ssh.py")], say=said.append)
    assert result.ok
    assert GITHUB in (rig.machine / "home/board/.config/gh/hosts.yml").read_text()
    assert_no_value("\n".join(said))


@pytest.mark.parametrize("diagnostic", ["read failed", "Please run 'az login'"])
def test_vault_cli_failure_only_reports_local_guidance(diagnostic):
    script = "import sys; print(sys.argv[1], file=sys.stderr); sys.exit(1)"
    source = fs.KeyVaultSource("test-vault", az=[sys.executable, "-I", "-c", script, diagnostic + " synthetic-marker"])
    with pytest.raises(fs.FleetSecretsError) as error:
        source.get("item")
    assert "synthetic-marker" not in str(error.value)
    assert ("az login" if "az login" in diagnostic else "exit 1") in str(error.value)


def test_vault_rejects_blank_cli_output():
    source = fs.KeyVaultSource("test-vault", az=[sys.executable, "-I", "-c", "print('   ')"])
    with pytest.raises(fs.FleetSecretsError, match="empty"):
        source.get("item")

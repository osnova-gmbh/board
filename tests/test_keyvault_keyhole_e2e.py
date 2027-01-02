import json
import secrets
import subprocess

import pytest

from scripts.verify_keyvault_keyhole_e2e import verify


@pytest.mark.parametrize("failure", ["missing", "disabled", "expired", "revoked", "future"])
def test_vault_rechecked_before_forwarding(tmp_path, capfd, failure, monkeypatch):
    monkeypatch.setenv("BOARD_DATA", str(tmp_path))
    token = secrets.token_hex(24)
    calls = []

    def run(argv):
        calls.append(argv)
        state = failure if len(calls) > 1 else "active"
        expiry = "2001-01-01T00:00:00Z" if state == "expired" else None
        start = "2099-01-01T00:00:00Z" if state == "future" else None
        payload = json.dumps([token, state != "disabled", expiry, start])
        if state in ("missing", "revoked"):
            return subprocess.CompletedProcess(argv, 1, "", state + token)
        return subprocess.CompletedProcess(argv, 0, payload, "")

    verify(tmp_path, "akv://probe-vault/canary", run)
    assert len(calls) == 2
    assert all("--vault-name" in call and "probe-vault" in call and "canary" in call for call in calls)
    assert all(token not in stream for stream in capfd.readouterr())


def test_windows_cli_path_and_process_contract():
    from pathlib import PureWindowsPath
    from unittest.mock import patch

    from board import fleet_secrets

    wrapper = str(PureWindowsPath("C:/Program Files/CLI/az.cmd"))
    token = secrets.token_hex(32)
    payload = json.dumps([token, True, None, None]).encode() + b"\r\n"
    with patch.object(fleet_secrets.sys, "platform", "win32"), \
            patch.object(fleet_secrets.shutil, "which", return_value=wrapper) as which, \
            patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, payload, b"")) as run:
        source = fleet_secrets.KeyVaultSource("probe-vault")
        result = source.get_active("canary")
        which.assert_called_once_with("az.cmd")
        argv = run.call_args.args[0]
        assert argv[:4] == [wrapper, "keyvault", "secret", "show"]
        assert run.call_args.kwargs["capture_output"]
        assert run.call_args.kwargs["timeout"] > 0
        assert token not in repr(run.call_args)
        assert secrets.compare_digest(result.reveal(), token)

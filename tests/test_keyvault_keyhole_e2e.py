import json
import secrets
import subprocess

import pytest

from scripts.verify_keyvault_keyhole_e2e import verify


@pytest.mark.parametrize("failure", ["missing", "disabled", "expired", "revoked", "future"])
def test_vault_rechecked_before_forwarding(tmp_path, capfd, failure):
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

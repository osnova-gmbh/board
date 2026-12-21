"""Exercise deployment checks without a server or a Hetzner account."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
LINUX = ROOT / "deploy/linux"
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux deployment tools")


def test_deployment_sources():
    setup = (LINUX / "setup-server.sh").read_text()
    for path in (LINUX / "setup-server.sh", LINUX / "enable-tailnet.sh"):
        subprocess.run(["bash", "-n", str(path)], check=True)
    assert "D=/root/board-deploy" in setup
    for name in ("board.service", "board-relay", "hcloud-use-token"):
        assert f'"$D/{name}"' in setup
    docs = (ROOT / "docs/vps.md").read_text()
    assert "~board/board/deploy" not in docs + setup
    assert docs.index("sha256sum -c -") < docs.index("bash /root/board-deploy/setup-server.sh")


@pytest.mark.parametrize(("existing", "attachments", "success"), [
    (True, [], False),
    (True, [{"id": 8, "status": "applied"}], False),
    (True, [{"id": 7, "status": "pending"}], False),
    (True, [{"id": 7, "status": "applied"}], True),
    (False, [], False),
    (False, [{"id": 7, "status": "applied"}], True),
])
def test_firewall_required_before_setup(tmp_path, existing, attachments, success):
    key = tmp_path / "key.pub"
    key.write_text("ssh-ed25519 YWJj test")
    cli = tmp_path / "hcloud"
    cli.write_text(f"#!{sys.executable}\n" + """
import json, os, sys
command = tuple(sys.argv[1:3])
with open("calls", "a") as log:
    print(*command, file=log)
responses = {
    ("ssh-key", "list"): [],
    ("ssh-key", "create"): None,
    ("firewall", "list"): [{"name": "board-1-fw"}],
    ("firewall", "replace-rules"): None,
    ("firewall", "describe"): {"id": 7},
    ("server", "list"): json.loads(os.environ["SERVERS"]),
    ("server", "create"): None,
    ("server", "describe"): {"public_net": {"firewalls": json.loads(os.environ["ATTACHED"])}},
    ("server", "ip"): "192.0.2.1",
}
print(json.dumps(responses[command]))
""")
    cli.chmod(0o700)
    env = dict(os.environ, HCLOUD=str(cli), HCLOUD_TOKEN="offline",
               SERVERS=json.dumps([{"name": "board-1"}] if existing else []), ATTACHED=json.dumps(attachments))
    result = subprocess.run(
        [sys.executable, "-I", str(ROOT / "deploy/hetzner/create_board_server.py"),
         "--ssh-key", str(key), "--admin-ip", "8.8.8.8"],
        cwd=tmp_path, env=env, text=True, capture_output=True, timeout=30,
    )
    calls = (tmp_path / "calls").read_text().splitlines()
    assert ("server create" in calls) == (not existing)
    assert ("server ip" in calls) == success
    assert result.returncode == (0 if success else 1), result.stderr
    assert ("next:" in result.stdout) == success
    if not success:
        assert "board-1-fw (ID 7) is not applied" in result.stderr

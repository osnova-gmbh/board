"""Exercise deployment checks without a server or a provider account."""
import json
import re
import os
import shutil
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _adapter():
    """The one provider adapter file in deploy/vps: the file that defines CLI."""
    import importlib.util
    for path in sorted((ROOT / "deploy/vps").glob("*.py")):
        if re.search(r"^CLI = ", path.read_text(), re.M):
            spec = importlib.util.spec_from_file_location("vps_adapter_under_test", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return path, module
    raise AssertionError("no adapter file defines CLI")


ADAPTER_PATH, ADAPTER = _adapter()
LINUX = ROOT / "deploy/linux"
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux deployment tools")


@pytest.fixture(autouse=True)
def adapter_file(monkeypatch):
    """The scripts name no default adapter: these tests run the one adapter file the repository ships."""
    monkeypatch.setenv("BOARD_VPS_PROVIDER", ADAPTER_PATH.stem)


def test_deployment_sources():
    setup = (LINUX / "setup-server.sh").read_text()
    for path in (LINUX / "setup-server.sh", LINUX / "enable-tailnet.sh"):
        subprocess.run(["bash", "-n", str(path)], check=True)
    assert "D=/root/board-deploy" in setup
    for name in ("board.service", "board-relay"):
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
    cli = tmp_path / ADAPTER.CLI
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
    env = dict(os.environ, **{ADAPTER.CLI_PATH_ENV: str(cli), ADAPTER.TOKEN_ENV: "offline"},
               SERVERS=json.dumps([{"name": "board-1"}] if existing else []), ATTACHED=json.dumps(attachments))
    result = subprocess.run(
        [sys.executable, "-I", str(ROOT / "deploy/vps/create_board_server.py"),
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


CREATE = ROOT / "deploy/vps/create_board_server.py"
RENDER = ROOT / "deploy/vps/render_cloud_init.py"
ONE_OFF_KEY = "tskey-auth-kAbC123CNTRL-0123456789abcdefghijklmnop"
COMMIT = "0123456789abcdef0123456789abcdef01234567"


def fake_cli(tmp_path, servers=()):
    """A provider CLI stand-in on disk: records every argument list and the firewall rules it was given."""
    key = tmp_path / "key.pub"
    key.write_text("ssh-ed25519 YWJj test")
    cli = tmp_path / ADAPTER.CLI
    cli.write_text(f"#!{sys.executable}\n" + """
import json, sys
args = sys.argv[1:]
with open("calls.jsonl", "a") as log:
    print(json.dumps(args), file=log)
if args[:2] in (["firewall", "create"], ["firewall", "replace-rules"]):
    rules = args[args.index("--rules-file") + 1]
    with open("rules.json", "w") as out:
        out.write(open(rules).read())
responses = {
    ("ssh-key", "list"): [],
    ("firewall", "list"): [],
    ("firewall", "describe"): {"id": 7},
    ("server", "list"): SERVERS,
    ("server", "describe"): {"public_net": {"firewalls": [{"id": 7, "status": "applied"}]}},
    ("server", "ip"): "192.0.2.1",
}
print(json.dumps(responses.get(tuple(args[:2]))))
""".replace("SERVERS", json.dumps([{"name": n} for n in servers])))
    cli.chmod(0o700)
    return key, cli


def run_create(tmp_path, *args, servers=()):
    key, cli = fake_cli(tmp_path, servers)
    env = dict(os.environ, **{ADAPTER.CLI_PATH_ENV: str(cli), ADAPTER.TOKEN_ENV: "offline"})
    result = subprocess.run([sys.executable, "-I", str(CREATE), "--ssh-key", str(key), *args],
                            cwd=tmp_path, env=env, text=True, capture_output=True, timeout=30)
    calls = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()] \
        if (tmp_path / "calls.jsonl").exists() else []
    return result, calls


def render(tmp_path, hostname="board-1", key=ONE_OFF_KEY):
    out = tmp_path / "user-data.yaml"
    result = subprocess.run([sys.executable, "-I", str(RENDER), "--hostname", hostname, "--out", str(out)],
                            env=dict(os.environ, TAILSCALE_AUTH_KEY=key), text=True, capture_output=True, timeout=30)
    return result, out


def test_no_public_ssh_creates_a_firewall_without_ssh_and_passes_the_user_data(tmp_path):
    rendered, user_data = render(tmp_path)
    assert rendered.returncode == 0, rendered.stderr
    result, calls = run_create(tmp_path, "--no-public-ssh", "--user-data", str(user_data))
    assert result.returncode == 0, result.stderr
    rules = json.loads((tmp_path / "rules.json").read_text())
    assert {r["protocol"] for r in rules} == {"udp", "icmp"}
    assert not any(r.get("port") == "22" for r in rules)
    create = next(c for c in calls if c[:2] == ["server", "create"])
    assert create[create.index("--user-data-from-file") + 1] == str(user_data)
    assert ONE_OFF_KEY not in result.stdout + result.stderr + json.dumps(calls)
    assert "ssh root@board-1" in result.stdout


def test_admin_ip_still_opens_ssh_to_that_address_only(tmp_path):
    result, calls = run_create(tmp_path, "--admin-ip", "8.8.8.8")
    assert result.returncode == 0, result.stderr
    ssh = [r for r in json.loads((tmp_path / "rules.json").read_text()) if r.get("port") == "22"]
    assert [r["source_ips"] for r in ssh] == [["8.8.8.8/32"]]
    assert not any("--user-data-from-file" in c for c in calls)


@pytest.mark.parametrize("args", [
    ["--no-public-ssh"],                                    # no first-boot file: the machine could never join the tailnet
    ["--no-public-ssh", "--admin-ip", "8.8.8.8", "--user-data", "x"],
    [],                                                     # neither SSH route
    ["--admin-ip", "10.0.0.1"],
    ["--admin-ip", "not-an-address"],
])
def test_create_refuses_unreachable_or_contradicting_arguments(tmp_path, args):
    result, calls = run_create(tmp_path, *args)
    assert result.returncode == 2
    assert not any(c[0] in {"server", "firewall"} for c in calls)


def test_no_public_ssh_refuses_to_close_ssh_on_an_existing_server(tmp_path):
    rendered, user_data = render(tmp_path)
    assert rendered.returncode == 0, rendered.stderr
    result, calls = run_create(tmp_path, "--no-public-ssh", "--user-data", str(user_data), servers=["board-1"])
    assert result.returncode == 2
    assert "already exists" in result.stderr and "--force-close-ssh" in result.stderr
    assert not any(c[0] == "firewall" or c[:2] == ["server", "create"] for c in calls)
    (tmp_path / "calls.jsonl").unlink()
    result, calls = run_create(tmp_path, "--no-public-ssh", "--user-data", str(user_data), "--force-close-ssh",
                               servers=["board-1"])
    assert result.returncode == 0, result.stderr
    assert not any(r.get("port") == "22" for r in json.loads((tmp_path / "rules.json").read_text()))
    assert not any(c[:2] == ["server", "create"] for c in calls)


def test_create_refuses_user_data_that_is_not_filled_in(tmp_path):
    template = ROOT / "deploy/vps/cloud-init.yaml.tmpl"
    result, calls = run_create(tmp_path, "--no-public-ssh", "--user-data", str(template))
    assert result.returncode == 2
    assert "@PLACEHOLDER@" in result.stderr
    assert not any(c[0] in {"server", "firewall"} for c in calls)
    plain = tmp_path / "plain.txt"
    plain.write_text("echo hi")
    result, _ = run_create(tmp_path, "--no-public-ssh", "--user-data", str(plain))
    assert result.returncode == 2 and "#cloud-config" in result.stderr


def test_rendered_cloud_init_joins_the_tailnet_and_deletes_the_key(tmp_path):
    result, out = render(tmp_path, hostname="board-7")
    assert result.returncode == 0, result.stderr
    assert oct(out.stat().st_mode & 0o777) == "0o600"
    assert ONE_OFF_KEY not in result.stdout + result.stderr
    text = out.read_text()
    assert text.startswith("#cloud-config")
    assert not re.search(r"@[A-Z_]+@", text)
    assert "hostname: board-7" in text and "--hostname=board-7" in text
    assert f'content: "{ONE_OFF_KEY}"' in text
    # the key is passed as a file, never on a command line, and the file and cloud-init's copies are removed after the join
    assert "--auth-key=file:/root/.tailnet-authkey" in text
    assert text.count(ONE_OFF_KEY) == 1
    assert text.index("tailscale up") < text.index("shred -u /root/.tailnet-authkey")
    assert "/var/lib/cloud/instance/user-data.txt" in text and "/var/lib/cloud/instance/scripts" in text

    doc = yaml.safe_load(text)
    assert doc["write_files"][0]["permissions"] == "0600"
    assert any("shred -u" in " ".join(c) for c in doc["runcmd"])
    # nothing opens SSH to the internet from inside the machine
    assert "ufw" not in text and "PermitRootLogin yes" not in text


@pytest.mark.parametrize(("hostname", "key"), [
    ("Board 1", ONE_OFF_KEY), ("board-1\nruncmd: [x]", ONE_OFF_KEY), ("board-1", "not-a-key"),
    ("board-1", ONE_OFF_KEY + '"\n  - evil'), ("board-1", ""),
])
def test_render_refuses_values_that_could_break_out_of_the_template(tmp_path, hostname, key):
    result, out = render(tmp_path, hostname, key)
    assert result.returncode == 2 and not out.exists()


def test_render_does_not_overwrite_a_file(tmp_path):
    out = tmp_path / "user-data.yaml"
    out.write_text("keep")
    result = subprocess.run([sys.executable, "-I", str(RENDER), "--hostname", "board-1", "--out", str(out)],
                            env=dict(os.environ, TAILSCALE_AUTH_KEY=ONE_OFF_KEY), text=True, capture_output=True, timeout=30)
    assert result.returncode == 2 and out.read_text() == "keep"


def test_setup_installs_a_pinned_commit_and_no_provider_token_helper():
    helper = ADAPTER.CLI + "-use-token"
    setup = (LINUX / "setup-server.sh").read_text()
    assert "BOARD_COMMIT" in setup and "checkout -q --detach $BOARD_COMMIT" in setup
    assert 'git rev-parse HEAD' in setup
    # no provider CLI or token helper is installed, and the script does not even name the CLI
    assert ADAPTER.CLI not in setup
    assert f"releases/latest/download/{ADAPTER.CLI}" not in setup
    assert not (LINUX / helper).exists()
    docs = (ROOT / "docs/vps.md").read_text()
    assert helper not in docs
    assert "BOARD_COMMIT='$revision'" in docs
    assert "--no-public-ssh" in docs and "render_cloud_init.py" in docs


def _unattended_upgrades_fragment():
    """The apt.conf fragment setup-server.sh writes, cut from the script's own heredoc."""
    setup = (LINUX / "setup-server.sh").read_text()
    found = re.findall(r"^cat > /etc/apt/apt\.conf\.d/(\S+) <<'EOF'\n(.*?)^EOF$", setup, re.M | re.S)
    assert len(found) == 1, "setup-server.sh writes exactly one apt.conf fragment"
    return found[0]


@pytest.mark.parametrize("reinstall", [False, True], ids=["standalone", "reinstall"])
def test_unattended_upgrades_never_reboot_the_server_mid_flight(tmp_path, reinstall):
    """apt itself parses the fragment: security updates must not reboot a server that is running agents."""
    name, body = _unattended_upgrades_fragment()
    parts = tmp_path / "apt.conf.d"
    parts.mkdir()
    if reinstall:
        # Reinstall must replace the old file, even when the package defaults allow reboots.
        (parts / "50unattended-upgrades").write_text(
            'Unattended-Upgrade::Automatic-Reboot "true";\n'
            'Unattended-Upgrade::Automatic-Reboot-WithUsers "true";\n'
        )
        (parts / "52board-unattended").write_text(
            'Unattended-Upgrade::Automatic-Reboot "true";\n'
            'Unattended-Upgrade::Automatic-Reboot-Time "04:00";\n'
        )
    (parts / name).write_text(body)
    # Let apt load the fragments in order without inheriting the test host's settings.
    config = tmp_path / "apt.conf"
    config.write_text(f'Dir::Etc::Parts "{parts}";\nDir::Etc::main "/dev/null";\n')
    apt_config = shutil.which("apt-config")
    if apt_config is None:
        pytest.skip("apt-config is not installed")

    def read_apt(*args):
        return subprocess.run([apt_config, *args], env=dict(os.environ, APT_CONFIG=str(config)),
                              text=True, capture_output=True, timeout=30, check=True).stdout

    dump = read_apt("dump", "Unattended-Upgrade")
    settings = dict(re.findall(r'^(\S+) "(.*)";$', dump, re.M))
    assert settings.get("Unattended-Upgrade::Automatic-Reboot") == "false"
    assert settings.get("Unattended-Upgrade::Automatic-Reboot-WithUsers") == "false"
    assert "Unattended-Upgrade::Automatic-Reboot-Time" not in settings
    for flag in ("Automatic-Reboot", "Automatic-Reboot-WithUsers"):
        check = read_apt("shell", "V", f"Unattended-Upgrade::{flag}/b")
        assert check.strip() == "V='false'", (flag, check)
    docs = (ROOT / "docs/vps.md").read_text()
    assert "reboot the server at 04:00" not in docs and "/var/run/reboot-required" in docs


@pytest.mark.parametrize("commit", ["main", "0123456", COMMIT.upper(), COMMIT + "0", "abc; rm -rf /"])
def test_setup_refuses_a_commit_that_is_not_a_full_hash(commit):
    done = subprocess.run(["bash", str(LINUX / "setup-server.sh")], env=dict(os.environ, BOARD_COMMIT=commit),
                          text=True, capture_output=True, timeout=30)
    assert done.returncode == 1 and "40-character" in done.stderr


def test_setup_accepts_a_full_hash_and_stops_at_the_root_check():
    done = subprocess.run(["bash", str(LINUX / "setup-server.sh")], env=dict(os.environ, BOARD_COMMIT=COMMIT),
                          text=True, capture_output=True, timeout=30)
    assert "run this as root" in done.stderr or os.getuid() == 0


def test_pinned_checkout_fragment_lands_on_exactly_the_commit(tmp_path):
    """The checkout commands from setup-server.sh, run for real against a local repository."""
    origin = tmp_path / "origin"
    git = lambda *a, cwd=origin: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", *a],
                                                cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()
    origin.mkdir()
    git("init", "-q", "-b", "main")
    (origin / "f").write_text("1")
    git("add", "f"); git("commit", "-qm", "one")
    pinned = git("rev-parse", "HEAD")
    (origin / "f").write_text("2")
    git("commit", "-qam", "two")
    line = next(ln for ln in (LINUX / "setup-server.sh").read_text().splitlines() if "git fetch -q origin $BOARD_COMMIT" in ln)
    script = line.strip()[len('as_board "'):-1].replace("\\\"", '"').replace("\\$", "$").replace("~/board", str(tmp_path / "board"))
    script = script.replace("$BOARD_REPO", str(origin)).replace("$BOARD_COMMIT", pinned)
    done = subprocess.run(["bash", "-c", script], text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert git("rev-parse", "HEAD", cwd=tmp_path / "board") == pinned


def test_provider_calls_live_in_one_adapter_file():
    folder = ROOT / "deploy/vps"
    name = ADAPTER_PATH.stem
    locations = [loc.strip().lower() for loc in ADAPTER.DEFAULT_LOCATIONS.split(",") if loc.strip()]
    assert not (ROOT / "deploy" / name).exists()
    for path in folder.iterdir():
        if path != ADAPTER_PATH and path.is_file():
            text = path.read_text(encoding="utf-8").lower()
            assert ADAPTER.CLI.lower() not in text, path.name
            assert ADAPTER.TOKEN_ENV.lower() not in text, path.name
            assert name.lower() not in text, path.name
            for token in (ADAPTER.CLI_PATH_ENV, ADAPTER.DEFAULT_SIZE, *locations):
                assert not re.search(rf"\b{re.escape(token.lower())}\b", text), (path.name, token)


def test_docs_and_runner_scripts_do_not_name_the_provider_cli():
    locations = [loc.strip().lower() for loc in ADAPTER.DEFAULT_LOCATIONS.split(",") if loc.strip()]
    for path in [ROOT / "docs/vps.md", ROOT / "docs/fleet.md", *(ROOT / "docs/research").rglob("*")]:
        if path.is_file() and path.suffix in {".md", ".sh", ".yaml"}:
            text = path.read_text(encoding="utf-8")
            low = text.lower()
            assert ADAPTER.CLI.lower() not in low and ADAPTER.TOKEN_ENV.lower() not in low, path
            assert ADAPTER_PATH.stem.lower() not in low, path
            for token in (ADAPTER.CLI_PATH_ENV, ADAPTER.DEFAULT_SIZE, *locations):
                assert not re.search(rf"\b{re.escape(token.lower())}\b", low), (path, token)

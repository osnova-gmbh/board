"""Behavioral regression tests for VPS runner security hardening & inventory scripts."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNNER_DIR = REPO_ROOT / "tests" / "fixtures" / "vps-runners"
CLOUD_INIT_PATH = RUNNER_DIR / "cloud-init.yaml"
PROVISION_SCRIPT = RUNNER_DIR / "provision-vps-runner.sh"
INVENTORY_SCRIPT = RUNNER_DIR / "inventory-private-repos.sh"

POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None or shutil.which("jq") is None,
    reason="POSIX bash + jq required for Linux runner script regression tests",
)


def _load_cloud_init_files() -> dict[str, str]:
    data = yaml.safe_load(CLOUD_INIT_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    files: dict[str, str] = {}
    for entry in data["write_files"]:
        files[entry["path"]] = entry["content"]
    return files


def _write_exec(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def test_cloud_init_yaml_and_daemon_json_parse() -> None:
    files = _load_cloud_init_files()
    assert "/etc/docker/daemon.json" in files
    daemon_cfg = json.loads(files["/etc/docker/daemon.json"])
    assert daemon_cfg["live-restore"] is True
    for expected in (
        "/usr/local/sbin/install-pinned-repos.sh",
        "/usr/local/sbin/gha-runner-net.sh",
        "/usr/local/sbin/gha-runner-rm-owned.sh",
        "/usr/local/sbin/gha-jit-runner.sh",
        "/etc/systemd/system/gha-runner@.service",
        "/etc/cron.daily/docker-runner-prune",
    ):
        assert expected in files
    assert "ExecStopPost=-/usr/local/sbin/gha-runner-rm-owned.sh %i" in files[
        "/etc/systemd/system/gha-runner@.service"
    ]


@POSIX_ONLY
def test_all_shell_scripts_pass_bash_n(tmp_path: Path) -> None:
    files = _load_cloud_init_files()
    targets: list[Path] = [PROVISION_SCRIPT, INVENTORY_SCRIPT]
    for path_str in (
        "/usr/local/sbin/install-pinned-repos.sh",
        "/usr/local/sbin/gha-runner-net.sh",
        "/usr/local/sbin/gha-runner-rm-owned.sh",
        "/usr/local/sbin/gha-jit-runner.sh",
        "/etc/cron.daily/docker-runner-prune",
    ):
        extracted = tmp_path / Path(path_str).name
        extracted.write_text(files[path_str], encoding="utf-8", newline="\n")
        targets.append(extracted)
    for target in targets:
        res = subprocess.run(["bash", "-n", str(target)], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f"bash -n failed for {target.name}: {res.stderr}"


@POSIX_ONLY
@pytest.mark.skipif(shutil.which("gpg") is None, reason="gpg required")
def test_verify_and_install_key_rejects_additional_signing_keys(tmp_path: Path) -> None:
    files = _load_cloud_init_files()
    script_text = files["/usr/local/sbin/install-pinned-repos.sh"]
    start = script_text.index("verify_and_install_key() {")
    end = (
        script_text.index("\n      # 1. Official Docker Engine", start)
        if "\n      # 1. Official Docker Engine" in script_text
        else script_text.index("\n# 1. Official Docker Engine", start)
    )
    fn_def = script_text[start:end]

    def make_gpg_key(name: str) -> tuple[str, Path]:
        # Keep the GnuPG homedir short so S.gpg-agent.extra stays under Linux's 108-byte AF_UNIX limit under xdist.
        with tempfile.TemporaryDirectory(prefix=f"gpg-{name[:3]}-") as raw_home:
            home = Path(raw_home)
            home.chmod(0o700)
            subprocess.run(
                [
                    "gpg",
                    "--homedir",
                    str(home),
                    "--batch",
                    "--passphrase",
                    "",
                    "--quick-generate-key",
                    f"{name} <{name}@example.test>",
                    "default",
                    "default",
                    "never",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            colons = subprocess.run(
                ["gpg", "--homedir", str(home), "--list-keys", "--with-colons"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            fpr = ""
            want = False
            for line in colons.splitlines():
                parts = line.split(":")
                if parts[0] == "pub":
                    want = True
                elif parts[0] == "sub":
                    want = False
                elif parts[0] == "fpr" and want:
                    fpr = parts[9]
                    break
            assert len(fpr) == 40
            out = tmp_path / f"{name}.asc"
            exported = subprocess.run(
                ["gpg", "--homedir", str(home), "--armor", "--export", fpr],
                check=True,
                capture_output=True,
            ).stdout
            out.write_bytes(exported)
            return fpr, out

    good_fpr, good_asc = make_gpg_key("vendor")
    rogue_fpr, rogue_asc = make_gpg_key("attacker")
    assert good_fpr != rogue_fpr

    bundle_asc = tmp_path / "bundle.asc"
    bundle_asc.write_bytes(good_asc.read_bytes() + b"\n" + rogue_asc.read_bytes())

    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    _write_exec(
        shim_bin / "curl",
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            set -euo pipefail
            src=""
            dst=""
            while [[ $# -gt 0 ]]; do
              case "$1" in
                -o) dst="$2"; shift 2 ;;
                https://*) src="${1#https://local.test/}"; shift ;;
                *) shift ;;
              esac
            done
            cp "${KEY_FIXTURE_DIR}/${src}" "${dst}"
            """
        ),
    )

    harness = _write_exec(
        tmp_path / "run_verify.sh",
        '#!/usr/bin/env bash\nset -euo pipefail\nTMPDIR_KEYS="$(mktemp -d)"\ntrap \'rm -rf "${TMPDIR_KEYS}"\' EXIT\n'
        + fn_def
        + '\nverify_and_install_key "$1" "$2" "$3"\n',
    )
    env = {**os.environ, "PATH": f"{shim_bin}:{os.environ['PATH']}", "KEY_FIXTURE_DIR": str(tmp_path)}

    dest_good = tmp_path / "good.asc"
    res_good = subprocess.run(
        [str(harness), "https://local.test/vendor.asc", good_fpr, str(dest_good)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_good.returncode == 0, res_good.stderr
    assert dest_good.exists()

    dest_wrong = tmp_path / "wrong.asc"
    res_wrong = subprocess.run(
        [str(harness), "https://local.test/attacker.asc", good_fpr, str(dest_wrong)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_wrong.returncode != 0
    assert not dest_wrong.exists()

    dest_bundle = tmp_path / "bundle_out.asc"
    res_bundle = subprocess.run(
        [str(harness), "https://local.test/bundle.asc", good_fpr, str(dest_bundle)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bundle.returncode != 0
    assert not dest_bundle.exists()


@POSIX_ONLY
def test_gha_runner_net_validates_existing_network_isolation_and_unexpected_subnets(tmp_path: Path) -> None:
    files = _load_cloud_init_files()
    net_script = _write_exec(tmp_path / "gha-runner-net.sh", files["/usr/local/sbin/gha-runner-net.sh"])
    state_file = tmp_path / "docker_state.json"
    state_file.write_text(json.dumps({"networks": {}, "containers": {}}), encoding="utf-8")

    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    _write_exec(shim_bin / "modprobe", "#!/usr/bin/env bash\nexit 0\n")
    _write_exec(
        shim_bin / "sysctl",
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            if [[ "${1:-}" == "-n" && "${2:-}" == "net.bridge.bridge-nf-call-iptables" ]]; then
              echo "${FAKE_BRIDGE_NF:-1}"
              exit 0
            fi
            exit 0
            """
        ),
    )
    for fw_tool in ("iptables", "ip6tables"):
        _write_exec(
            shim_bin / fw_tool,
            textwrap.dedent(
                f"""\
                #!/usr/bin/env bash
                set -euo pipefail
                rules_file="${{FAKE_FW_LOG:-{tmp_path}/{fw_tool}.rules}}"
                touch "${{rules_file}}"
                case "${{1:-}}" in
                  -L) exit 0 ;;
                  -C)
                    shift
                    rule="$*"
                    grep -Fxq -- "${{rule}}" "${{rules_file}}"
                    ;;
                  -I)
                    shift
                    chain="$1"; shift
                    if [[ "$1" =~ ^[0-9]+$ ]]; then shift; fi
                    echo "${{chain}} $*" >> "${{rules_file}}"
                    ;;
                esac
                """
            ),
        )
    _write_exec(
        shim_bin / "docker",
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json, os, sys
            state_path = os.environ["FAKE_DOCKER_STATE"]
            with open(state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            args = sys.argv[1:]
            if args[:2] == ["network", "inspect"]:
                net = args[2]
                if net not in state["networks"]:
                    sys.exit(1)
                print(json.dumps([state["networks"][net]]))
                sys.exit(0)
            if args[:2] == ["network", "create"]:
                driver = "bridge"
                subnet = ""
                labels = {}
                opts = {}
                i = 2
                while i < len(args) - 1:
                    if args[i] == "--driver":
                        driver = args[i + 1]; i += 2
                    elif args[i] == "--subnet":
                        subnet = args[i + 1]; i += 2
                    elif args[i] == "--label":
                        k, v = args[i + 1].split("=", 1)
                        labels[k] = v; i += 2
                    elif args[i] == "-o":
                        k, v = args[i + 1].split("=", 1)
                        opts[k] = v; i += 2
                    else:
                        i += 1
                name = args[-1]
                state["networks"][name] = {
                    "Name": name,
                    "Driver": driver,
                    "EnableIPv6": False,
                    "Options": opts,
                    "IPAM": {"Config": [{"Subnet": subnet}]},
                    "Labels": labels,
                }
                with open(state_path, "w", encoding="utf-8") as f:
                    json.dump(state, f)
                sys.exit(0)
            sys.exit(1)
            """
        ),
    )

    base_env = {
        **os.environ,
        "PATH": f"{shim_bin}:{os.environ['PATH']}",
        "FAKE_DOCKER_STATE": str(state_file),
        "MAX_SLOTS": "2",
    }

    r1 = subprocess.run([str(net_script)], env=base_env, capture_output=True, text=True, check=False)
    assert r1.returncode == 0, r1.stderr
    r2 = subprocess.run([str(net_script)], env=base_env, capture_output=True, text=True, check=False)
    assert r2.returncode == 0, r2.stderr

    # Drifted enable_icc=true MUST fail closed.
    state: dict[str, Any] = json.loads(state_file.read_text(encoding="utf-8"))
    state["networks"]["gha-slot-1"]["Options"]["com.docker.network.bridge.enable_icc"] = "true"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    r_icc = subprocess.run([str(net_script)], env=base_env, capture_output=True, text=True, check=False)
    assert r_icc.returncode != 0
    assert "fails isolation validation" in r_icc.stderr

    # Wrong bridge name MUST fail closed.
    state["networks"]["gha-slot-1"]["Options"]["com.docker.network.bridge.enable_icc"] = "false"
    state["networks"]["gha-slot-1"]["Options"]["com.docker.network.bridge.name"] = "br-wrong"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    assert subprocess.run([str(net_script)], env=base_env, capture_output=True, text=True, check=False).returncode != 0

    # Extra/unexpected IPAM subnet alongside the expected subnet MUST fail closed.
    state["networks"]["gha-slot-1"]["Options"]["com.docker.network.bridge.name"] = "br-gha1"
    state["networks"]["gha-slot-1"]["IPAM"]["Config"] = [
        {"Subnet": "172.30.1.0/29"},
        {"Subnet": "10.99.0.0/24"},
    ]
    state_file.write_text(json.dumps(state), encoding="utf-8")
    r_extra_subnet = subprocess.run([str(net_script)], env=base_env, capture_output=True, text=True, check=False)
    assert r_extra_subnet.returncode != 0
    assert "sole subnet=172.30.1.0/29" in r_extra_subnet.stderr

    # Unexpected EnableIPv6=true MUST fail closed.
    state["networks"]["gha-slot-1"]["IPAM"]["Config"] = [{"Subnet": "172.30.1.0/29"}]
    state["networks"]["gha-slot-1"]["EnableIPv6"] = True
    state_file.write_text(json.dumps(state), encoding="utf-8")
    assert subprocess.run([str(net_script)], env=base_env, capture_output=True, text=True, check=False).returncode != 0

    # Missing IPv6 state is ambiguous, not evidence that IPv6 is disabled.
    del state["networks"]["gha-slot-1"]["EnableIPv6"]
    state_file.write_text(json.dumps(state), encoding="utf-8")
    assert subprocess.run([str(net_script)], env=base_env, capture_output=True, text=True, check=False).returncode != 0

    # Disabled br_netfilter sysctl MUST fail closed.
    state["networks"]["gha-slot-1"]["EnableIPv6"] = False
    state_file.write_text(json.dumps(state), encoding="utf-8")
    r_nf = subprocess.run(
        [str(net_script)],
        env={**base_env, "FAKE_BRIDGE_NF": "0"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_nf.returncode != 0
    assert "bridge-nf-call-iptables" in r_nf.stderr


@POSIX_ONLY
def test_gha_jit_runner_rejects_unexpected_network_subnets_before_launch(tmp_path: Path) -> None:
    files = _load_cloud_init_files()
    env_file = tmp_path / "runner.env"
    env_file.write_text(
        textwrap.dedent(
            """\
            KEYHOLE_JIT_URL="https://keyhole.invalid/ops/v1/github/jitconfig"
            KEYHOLE_HOST_TOKEN="tok_test_123"
            RUNNER_IMAGE="ghcr.io/actions/actions-runner@sha256:10b27a808cadac719f97ba54e0aad3f97de2809fae33a9d7c0e7173147952359"
            """
        ),
        encoding="utf-8",
    )
    env_file.chmod(0o600)

    # Point extracted test copy of gha-jit-runner.sh at tmp env file while keeping production script hardcoded.
    jit_text = files["/usr/local/sbin/gha-jit-runner.sh"].replace(
        'ENV_FILE="/etc/gha-runner/env"',
        f'ENV_FILE="{env_file}"',
    )
    jit_script = _write_exec(tmp_path / "gha-jit-runner.sh", jit_text)

    state_file = tmp_path / "net_state.json"
    curl_called = tmp_path / "curl_called"
    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    _write_exec(
        shim_bin / "stat",
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            if [[ "${1:-}" == "-c" && "${2:-}" == "%a" ]]; then echo "600"; exit 0; fi
            if [[ "${1:-}" == "-c" && "${2:-}" == "%u:%g" ]]; then echo "0:0"; exit 0; fi
            exec /usr/bin/stat "$@"
            """
        ),
    )
    _write_exec(shim_bin / "curl", f"#!/usr/bin/env bash\ntouch '{curl_called}'\nexit 99\n")
    _write_exec(
        shim_bin / "docker",
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json, os, sys
            args = sys.argv[1:]
            if args[:2] == ["network", "inspect"]:
                print(open(os.environ["FAKE_NET_JSON"], encoding="utf-8").read())
                sys.exit(0)
            sys.exit(99)
            """
        ),
    )

    env = {**os.environ, "PATH": f"{shim_bin}:{os.environ['PATH']}", "FAKE_NET_JSON": str(state_file)}

    # Extra unexpected subnet on gha-slot-1 MUST fail closed before calling curl or docker run.
    state_file.write_text(
        json.dumps(
            [
                {
                    "Name": "gha-slot-1",
                    "Driver": "bridge",
                    "EnableIPv6": False,
                    "Options": {
                        "com.docker.network.bridge.name": "br-gha1",
                        "com.docker.network.bridge.enable_icc": "false",
                    },
                    "IPAM": {"Config": [{"Subnet": "172.30.1.0/29"}, {"Subnet": "10.88.0.0/24"}]},
                    "Labels": {"managed-by": "osnova-gha-runner", "osnova.slot": "1"},
                }
            ]
        ),
        encoding="utf-8",
    )
    res = subprocess.run([str(jit_script), "1"], env=env, capture_output=True, text=True, check=False)
    assert res.returncode != 0
    assert "failed isolation check before launch" in res.stderr
    net = json.loads(state_file.read_text(encoding="utf-8"))
    net[0]["IPAM"]["Config"].pop()
    del net[0]["EnableIPv6"]
    state_file.write_text(json.dumps(net), encoding="utf-8")
    res = subprocess.run([str(jit_script), "1"], env=env, capture_output=True, text=True, check=False)
    assert "failed isolation check before launch" in res.stderr
    original = env_file.read_text(encoding="utf-8")
    for invalid in (original.replace("tok_test_123", "bad\nheader"), original.replace("/ops/", "/svc/")):
        env_file.write_text(invalid, encoding="utf-8")
        res = subprocess.run([str(jit_script), "1"], env=env, capture_output=True, text=True, check=False)
        assert res.returncode != 0
        assert "invalid Keyhole endpoint or token format" in res.stderr
        assert "bad" not in res.stderr
    assert not curl_called.exists()


@POSIX_ONLY
def test_ownership_verified_deletion_by_id_and_slot_validation(tmp_path: Path) -> None:
    files = _load_cloud_init_files()
    rm_script = _write_exec(tmp_path / "gha-runner-rm-owned.sh", files["/usr/local/sbin/gha-runner-rm-owned.sh"])
    jit_script = _write_exec(tmp_path / "gha-jit-runner.sh", files["/usr/local/sbin/gha-jit-runner.sh"])

    cid_owned = "a1b2c3d4e5f60123456789abcdef0123456789abcdef0123456789abcdef0002"
    rm_log = tmp_path / "docker_rm.log"
    state_file = tmp_path / "docker_state.json"
    state_file.write_text(
        json.dumps(
            {
                "containers": {
                    "gha-slot-1": {
                        "Id": "a1b2c3d4e5f60123456789abcdef0123456789abcdef0123456789abcdef0001",
                        "Config": {"Labels": {"managed-by": "other-service"}},
                    },
                    "gha-slot-2": {
                        "Id": cid_owned,
                        "Config": {"Labels": {"managed-by": "osnova-gha-runner", "osnova.slot": "2"}},
                    },
                    "gha-slot-3": {
                        "Id": "a1b2c3d4e5f60123456789abcdef0123456789abcdef0123456789abcdef0003",
                        "Config": {"Labels": {"managed-by": "osnova-gha-runner", "osnova.slot": "9"}},
                    },
                    "gha-slot-5": {
                        "Id": "not-a-valid-hex-id",
                        "Config": {"Labels": {"managed-by": "osnova-gha-runner", "osnova.slot": "5"}},
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    _write_exec(
        shim_bin / "docker",
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json, os, sys
            state_path = os.environ["FAKE_DOCKER_STATE"]
            rm_log = os.environ["FAKE_RM_LOG"]
            with open(state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            args = sys.argv[1:]
            if os.environ.get("FAKE_DAEMON_ERROR") == "1":
                sys.stderr.write("Cannot connect to the Docker daemon at unix:///var/run/docker.sock\\n")
                sys.exit(1)
            if args[:2] == ["container", "inspect"]:
                name = args[2]
                if name not in state["containers"]:
                    sys.stderr.write(f"Error response from daemon: No such container: {name}\\n")
                    sys.exit(1)
                print(json.dumps([state["containers"][name]]))
                sys.exit(0)
            if args[:2] == ["rm", "-f"]:
                target = args[2]
                with open(rm_log, "a", encoding="utf-8") as lf:
                    lf.write(target + "\\n")
                for cname, cdata in list(state["containers"].items()):
                    if cname == target or cdata.get("Id") == target:
                        state["containers"].pop(cname, None)
                with open(state_path, "w", encoding="utf-8") as f:
                    json.dump(state, f)
                sys.exit(0)
            sys.exit(1)
            """
        ),
    )

    env = {
        **os.environ,
        "PATH": f"{shim_bin}:{os.environ['PATH']}",
        "FAKE_DOCKER_STATE": str(state_file),
        "FAKE_RM_LOG": str(rm_log),
    }

    # 1. Malformed and leading-zero slot numbers MUST be rejected by both scripts.
    for bad_slot in ("0", "01", "08", "010", "13", "-1", "1a", "abc"):
        assert subprocess.run([str(rm_script), bad_slot], env=env, capture_output=True, text=True, check=False).returncode != 0
        assert subprocess.run([str(jit_script), bad_slot], env=env, capture_output=True, text=True, check=False).returncode != 0

    # 2. Unowned container gha-slot-1 MUST NOT be deleted.
    r_unowned = subprocess.run([str(rm_script), "1"], env=env, capture_output=True, text=True, check=False)
    assert r_unowned.returncode != 0
    assert "refusing to remove" in r_unowned.stderr
    assert "gha-slot-1" in json.loads(state_file.read_text(encoding="utf-8"))["containers"]

    # 3. Mismatched osnova.slot label MUST NOT be deleted.
    assert subprocess.run([str(rm_script), "3"], env=env, capture_output=True, text=True, check=False).returncode != 0
    assert "gha-slot-3" in json.loads(state_file.read_text(encoding="utf-8"))["containers"]

    # 4. Invalid container ID MUST fail closed without calling docker rm.
    assert subprocess.run([str(rm_script), "5"], env=env, capture_output=True, text=True, check=False).returncode != 0
    assert "gha-slot-5" in json.loads(state_file.read_text(encoding="utf-8"))["containers"]
    assert not rm_log.exists()

    # 5. Properly owned container gha-slot-2 MUST be deleted by verified immutable container ID (never by name).
    r_owned = subprocess.run([str(rm_script), "2"], env=env, capture_output=True, text=True, check=False)
    assert r_owned.returncode == 0, r_owned.stderr
    assert "gha-slot-2" not in json.loads(state_file.read_text(encoding="utf-8"))["containers"]
    assert rm_log.read_text(encoding="utf-8").splitlines() == [cid_owned]

    # 6. Absent container (genuine "No such container") exits 0 cleanly.
    r_absent = subprocess.run([str(rm_script), "4"], env=env, capture_output=True, text=True, check=False)
    assert r_absent.returncode == 0, r_absent.stderr

    # 7. Docker daemon error on inspect MUST fail closed (not treated as absent).
    r_daemon = subprocess.run(
        [str(rm_script), "4"],
        env={**env, "FAKE_DAEMON_ERROR": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_daemon.returncode != 0
    assert "failed to inspect container" in r_daemon.stderr


@POSIX_ONLY
def test_inventory_redacts_credential_labels_and_rejects_ambiguous_denied_reads(tmp_path: Path) -> None:
    secret_tokens = [
        "ghp_SUPERSECRETTOKEN999999abcdef",
        "github_pat_11ABCDEF0123456789_xyzXYZ0123456789abcdef",
        "sk-or-v1-0123456789abcdef0123456789abcdef",
        "AKIAIOSFODNN7EXAMPLE",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV",
        "supersecretbearertoken1234",
        "admin:SuperPass99@internal.db.local",
        "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90",
        "https://internal-secret.corp.example/hook?token=ABC123",
        "POSTGRES_PASSWORD=UltraSecretDbPass42",
        "SENSITIVE_ACCOUNT_EMAIL=ceo@private.example",
        "SuperSecretApiKey42",
    ]
    trunk_yaml = textwrap.dedent(
        f"""\
        version: 0.1
        cli:
          endpoint: {secret_tokens[8]}
        merge:
          required_statuses:
            - PRIVATE-check
            - lint
            - tests (ubuntu-latest)
            - build-and-test-ubuntu-24-04-python-3-12
            - deploy-{secret_tokens[0]}
            - pat-{secret_tokens[1]}
            - eval-{secret_tokens[2]}
            - aws-{secret_tokens[3]}
            - jwt-{secret_tokens[4]}
            - Bearer {secret_tokens[5]}
            - db-{secret_tokens[6]}
            - hex-{secret_tokens[7]}
            - api-key={secret_tokens[11]}
        """
    )
    workflow_yaml = textwrap.dedent(
        f"""\
        name: ci
        on:
          push:
            branches: [main]
          pull_request:
        concurrency:
          group: ci-${{{{ github.ref }}}}
          cancel-in-progress: ${{{{ !startsWith(github.head_ref, 'trunk-merge/') }}}}
        jobs:
          PRIVATE_job_{secret_tokens[0]}:
            runs-on: [self-hosted, PRIVATE-host]
            services:
              postgres:
                image: postgres:16
                env:
                  {secret_tokens[9]}
            steps:
              - run: |
                  curl -H "Authorization: Bearer {secret_tokens[0]}" {secret_tokens[8]}
                  sudo apt-get update && docker build .
        """
    )

    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    _write_exec(
        shim_bin / "gh",
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json, os, sys
            if sys.argv[1] != "api":
                sys.exit(2)
            endpoint = sys.argv[2]
            cfg = json.loads(open(os.environ["FAKE_GH_CFG"], encoding="utf-8").read())
            resp = cfg.get(endpoint)
            if resp is None:
                sys.stderr.write("gh: Not Found (HTTP 404)\\n")
                print(json.dumps({"message": "Not Found", "status": "404"}))
                sys.exit(1)
            if isinstance(resp, dict) and resp.get("__raw_err__"):
                sys.stderr.write(resp["__raw_err__"] + "\\n")
                if resp.get("__raw_out__"):
                    print(resp["__raw_out__"])
                sys.exit(1)
            if isinstance(resp, dict) and resp.get("__http_error__"):
                code = resp["__http_error__"]
                msg = resp.get("__msg__", "Resource not accessible by integration")
                sys.stderr.write(f"gh: {msg} (HTTP {code})\\n")
                print(json.dumps({"message": msg, "status": str(code)}))
                sys.exit(1)
            print(json.dumps(resp))
            """
        ),
    )

    def make_happy_cfg() -> dict[str, Any]:
        cfg: dict[str, Any] = {
            "orgs/osnova-gmbh": {
                "login": "osnova-gmbh",
                "plan": {"name": "team"},
                "owned_private_repos": 5,
                "public_repos": 3,
                "billing_email": secret_tokens[10],
            },
            "orgs/osnova-gmbh/actions/runner-groups": {
                "runner_groups": [
                    {"id": 1, "name": "Default", "visibility": "all", "allows_public_repositories": True, "default": True},
                    {"id": 42, "name": "vps-private", "visibility": "selected", "allows_public_repositories": False, "default": False},
                ]
            },
            "orgs/osnova-gmbh/settings/billing/actions": {
                "total_minutes_used": 12000,
                "total_paid_minutes_used": 9000,
                "included_minutes": 3000,
                "minutes_used_breakdown": {"UBUNTU": 10000, "WINDOWS": 2000},
                "internal_account_note": secret_tokens[10],
            },
        }
        repos = ["agent-db", "cogit-library", "cogit-saas-migrate", "cogit-core", "cogit-app"]
        for idx, repo in enumerate(repos):
            cfg[f"repos/osnova-gmbh/{repo}"] = {
                "full_name": f"osnova-gmbh/{repo}",
                "private": True,
                "default_branch": "PRIVATE-branch",
            }
            cfg[f"repos/osnova-gmbh/{repo}/contents"] = [
                {"name": "README.md", "type": "file"},
            ]
            if idx != 1:  # cogit-library has genuine unambiguous 404 after verified root contents read
                cfg[f"repos/osnova-gmbh/{repo}/contents/.trunk/trunk.yaml"] = {
                    "content": base64.b64encode(trunk_yaml.encode("utf-8")).decode("ascii")
                }
            cfg[f"repos/osnova-gmbh/{repo}/contents/.github/workflows"] = [
                {"name": "PRIVATE.yml", "type": "file"}
            ]
            cfg[f"repos/osnova-gmbh/{repo}/contents/.github/workflows/PRIVATE.yml"] = {
                "content": base64.b64encode(workflow_yaml.encode("utf-8")).decode("ascii")
            }
        return cfg

    cfg_path = tmp_path / "gh_cfg.json"
    env = {**os.environ, "PATH": f"{shim_bin}:{os.environ['PATH']}", "FAKE_GH_CFG": str(cfg_path)}

    def probe(cfg: dict[str, Any]) -> subprocess.CompletedProcess[str]:
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        res = subprocess.run([str(INVENTORY_SCRIPT), "osnova-gmbh"], env=env, capture_output=True, text=True, check=False)
        for marker in [*secret_tokens, "PRIVATE", "tests (ubuntu-latest)", "build-and-test-ubuntu-24-04-python-3-12"]:
            assert marker not in res.stdout + res.stderr
        return res

    res_ok = probe(make_happy_cfg())
    assert res_ok.returncode == 0, res_ok.stderr
    assert '"required_status_count": 13' in res_ok.stdout
    assert '"self_hosted_label": true' in res_ok.stdout
    assert '"has_sudo_or_apt": true' in res_ok.stdout
    assert '"has_services": true' in res_ok.stdout
    assert '"has_docker_cmd": true' in res_ok.stdout

    directory = "repos/osnova-gmbh/agent-db/contents/.github/workflows"
    cfg = make_happy_cfg()
    cfg[directory] = []
    empty = probe(cfg)
    assert empty.returncode == 0
    assert empty.stdout.count('"workflow_count": 0') == 1
    for invalid in ({"message": "PRIVATE"}, [{}], [{"type": "file", "name": "PRIVATE\n.yml"}], "PRIVATE"):
        cfg[directory] = invalid
        result = probe(cfg)
        assert result.returncode != 0
        assert "workflow_count" not in result.stdout

    cfg = make_happy_cfg()
    del cfg[directory]
    cfg["repos/osnova-gmbh/agent-db/contents"] = [{"type": "dir", "name": ".github"}]
    cfg["repos/osnova-gmbh/agent-db/contents/.github"] = [{"type": "dir", "name": "workflows"}]
    inconsistent = probe(cfg)
    assert inconsistent.returncode != 0
    assert "workflow_count" not in inconsistent.stdout

    # 2. Denied AND ambiguous reads MUST fail closed (exit 1).
    denied_mutations = [
        ("redacted_org_plan", lambda c: c["orgs/osnova-gmbh"].update({"plan": None, "owned_private_repos": None})),
        ("incomplete_groups", lambda c: c["orgs/osnova-gmbh/actions/runner-groups"].update(total_count=3)),
        ("redacted_group", lambda c: c["orgs/osnova-gmbh/actions/runner-groups"]["runner_groups"][0].pop("allows_public_repositories")),
        ("redacted_billing", lambda c: c["orgs/osnova-gmbh/settings/billing/actions"].pop("included_minutes")),
        ("runner_groups_403", lambda c: c.__setitem__("orgs/osnova-gmbh/actions/runner-groups", {"__http_error__": 403})),
        ("billing_403", lambda c: c.__setitem__("orgs/osnova-gmbh/settings/billing/actions", {"__http_error__": 403})),
        (
            "root_contents_404_metadata_only_token",
            lambda c: c.pop("repos/osnova-gmbh/agent-db/contents", None),
        ),
        (
            "trunk_yaml_403",
            lambda c: c.__setitem__("repos/osnova-gmbh/agent-db/contents/.trunk/trunk.yaml", {"__http_error__": 403}),
        ),
        (
            "trunk_yaml_ambiguous_403_with_not_found_text",
            lambda c: c.__setitem__(
                "repos/osnova-gmbh/agent-db/contents/.trunk/trunk.yaml",
                {"__http_error__": 403, "__msg__": "Not Found: resource not accessible by integration"},
            ),
        ),
        (
            "workflows_dir_ambiguous_500_with_not_found_text",
            lambda c: c.__setitem__(
                "repos/osnova-gmbh/agent-db/contents/.github/workflows",
                {"__http_error__": 500, "__msg__": "Upstream Not Found"},
            ),
        ),
        (
            "trunk_yaml_ambiguous_non_404_raw_not_found",
            lambda c: c.__setitem__(
                "repos/osnova-gmbh/agent-db/contents/.trunk/trunk.yaml",
                {"__raw_err__": "gh: Not Found (ambiguous proxy error)", "__raw_out__": ""},
            ),
        ),
        (
            "workflows_dir_403",
            lambda c: c.__setitem__("repos/osnova-gmbh/agent-db/contents/.github/workflows", {"__http_error__": 403}),
        ),
        (
            "workflow_file_403",
            lambda c: c.__setitem__("repos/osnova-gmbh/agent-db/contents/.github/workflows/PRIVATE.yml", {"__http_error__": 403}),
        ),
    ]
    for label, mutate in denied_mutations:
        cfg = make_happy_cfg()
        mutate(cfg)
        res_denied = probe(cfg)
        assert res_denied.returncode != 0, f"Expected fail-closed exit on {label}, got 0"


@POSIX_ONLY
def test_provision_script_firewall_fail_closed_and_console_bootstrap(tmp_path: Path) -> None:
    fw_state = tmp_path / "fw.json"
    fw_state.write_text(
        json.dumps(
            {
                "name": "osnova-gha-runner-fw",
                "rules": [
                    {"direction": "in", "protocol": "tcp", "port": "22", "source_ips": ["0.0.0.0/0"]},
                    {"direction": "out", "protocol": "tcp", "port": "1-65535", "destination_ips": ["0.0.0.0/0", "::/0"]},
                    {"direction": "out", "protocol": "udp", "port": "1-65535", "destination_ips": ["0.0.0.0/0", "::/0"]},
                    {"direction": "out", "protocol": "icmp", "destination_ips": ["0.0.0.0/0", "::/0"]},
                ],
            }
        ),
        encoding="utf-8",
    )

    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    _write_exec(shim_bin / "az", "#!/usr/bin/env bash\necho fake-api-token\n")
    _write_exec(
        shim_bin / "vps-cli",
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json, os, sys
            fw_path = os.environ["FAKE_FW_STATE"]
            if os.environ.get("VPS_API_TOKEN") != "fake-api-token":
                sys.stderr.write("token not exported to the CLI\\n")
                sys.exit(3)
            args = sys.argv[1:]
            if args[:2] == ["firewall", "describe"]:
                print(open(fw_path, encoding="utf-8").read())
                sys.exit(0)
            if args[:2] == ["firewall", "replace-rules"]:
                rules_file = args[args.index("--rules-file") + 1]
                rules = json.loads(open(rules_file, encoding="utf-8").read())
                with open(fw_path, "w", encoding="utf-8") as f:
                    json.dump({"name": args[2], "rules": rules}, f)
                sys.exit(0)
            if args[:2] == ["server-type", "describe"]:
                print(json.dumps({"name": args[2], "locations": [{"name": "loc-a", "deprecation": None}, {"name": "loc-b", "deprecation": None}]}))
                sys.exit(0)
            if args[:2] == ["server", "create"]:
                loc = args[args.index("--location") + 1]
                if loc == "loc-a":
                    sys.stderr.write("resource_unavailable\\n")
                    sys.exit(1)
                sys.exit(0)
            sys.exit(1)
            """
        ),
    )

    env = {
        **os.environ,
        "PATH": f"{shim_bin}:{os.environ['PATH']}",
        "FAKE_FW_STATE": str(fw_state),
        "AZURE_KEYVAULT_NAME": "kv-test",
        "VPS_SSH_KEY": "owner-key",
        "VPS_CLI": "vps-cli",
        "VPS_TOKEN_VAR": "VPS_API_TOKEN",
    }

    r_drift = subprocess.run(
        [str(PROVISION_SCRIPT), "--types", "type-a", "--locations", "loc-a,loc-b"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_drift.returncode != 0
    assert "unexpected inbound rules" in r_drift.stderr

    r_ok = subprocess.run(
        [str(PROVISION_SCRIPT), "--reconcile-firewall", "--types", "type-a", "--locations", "loc-a,loc-b"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_ok.returncode == 0, r_ok.stderr
    assert "Reset Root Password" in r_ok.stdout
    assert "cloud-init status --wait" in r_ok.stdout
    assert "passwd -l root" in r_ok.stdout
    reconciled = json.loads(fw_state.read_text(encoding="utf-8"))
    assert all(rule["direction"] != "in" for rule in reconciled["rules"])

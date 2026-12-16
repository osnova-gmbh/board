"""Behavioral regression tests for Hetzner runner security hardening & inventory scripts."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import textwrap
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNNER_DIR = REPO_ROOT / "docs" / "research" / "hetzner-runners"
CLOUD_INIT_PATH = RUNNER_DIR / "cloud-init.yaml"
PROVISION_SCRIPT = RUNNER_DIR / "provision-hetzner-runner.sh"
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
    # Extract verify_and_install_key() definition from the real embedded script.
    start = script_text.index("verify_and_install_key() {")
    end = script_text.index("\n      # 1. Official Docker Engine", start) if "\n      # 1. Official Docker Engine" in script_text else script_text.index("\n# 1. Official Docker Engine", start)
    fn_def = script_text[start:end]

    def make_gpg_key(name: str) -> tuple[str, Path]:
        home = tmp_path / f"gnupg_{name}"
        home.mkdir(mode=0o700)
        subprocess.run(
            ["gpg", "--homedir", str(home), "--batch", "--passphrase", "", "--quick-generate-key", f"{name} <{name}@example.test>", "default", "default", "never"],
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
        "#!/usr/bin/env bash\nset -euo pipefail\nTMPDIR_KEYS=\"$(mktemp -d)\"\ntrap 'rm -rf \"${TMPDIR_KEYS}\"' EXIT\n"
        + fn_def
        + '\nverify_and_install_key "$1" "$2" "$3"\n',
    )
    env = {**os.environ, "PATH": f"{shim_bin}:{os.environ['PATH']}", "KEY_FIXTURE_DIR": str(tmp_path)}

    # 1. Exact single pinned key succeeds.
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

    # 2. Wrong fingerprint fails closed.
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

    # 3. Valid key + additional rogue primary signing key MUST fail closed.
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
def test_gha_runner_net_validates_existing_network_isolation(tmp_path: Path) -> None:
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

    # 1. Fresh creation succeeds and is idempotent.
    r1 = subprocess.run([str(net_script)], env=base_env, capture_output=True, text=True, check=False)
    assert r1.returncode == 0, r1.stderr
    r2 = subprocess.run([str(net_script)], env=base_env, capture_output=True, text=True, check=False)
    assert r2.returncode == 0, r2.stderr

    # 2. Existing network with drifted enable_icc=true MUST fail closed.
    state: dict[str, Any] = json.loads(state_file.read_text(encoding="utf-8"))
    state["networks"]["gha-slot-1"]["Options"]["com.docker.network.bridge.enable_icc"] = "true"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    r_icc = subprocess.run([str(net_script)], env=base_env, capture_output=True, text=True, check=False)
    assert r_icc.returncode != 0
    assert "fails isolation validation" in r_icc.stderr

    # 3. Existing network with wrong bridge name MUST fail closed.
    state["networks"]["gha-slot-1"]["Options"]["com.docker.network.bridge.enable_icc"] = "false"
    state["networks"]["gha-slot-1"]["Options"]["com.docker.network.bridge.name"] = "br-wrong"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    r_br = subprocess.run([str(net_script)], env=base_env, capture_output=True, text=True, check=False)
    assert r_br.returncode != 0

    # 4. Disabled br_netfilter sysctl MUST fail closed.
    state["networks"]["gha-slot-1"]["Options"]["com.docker.network.bridge.name"] = "br-gha1"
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
def test_ownership_verified_deletion_and_slot_validation(tmp_path: Path) -> None:
    files = _load_cloud_init_files()
    rm_script = _write_exec(tmp_path / "gha-runner-rm-owned.sh", files["/usr/local/sbin/gha-runner-rm-owned.sh"])
    jit_script = _write_exec(tmp_path / "gha-jit-runner.sh", files["/usr/local/sbin/gha-jit-runner.sh"])

    state_file = tmp_path / "docker_state.json"
    state_file.write_text(
        json.dumps(
            {
                "containers": {
                    "gha-slot-1": {"Config": {"Labels": {"managed-by": "other-service"}}},
                    "gha-slot-2": {"Config": {"Labels": {"managed-by": "osnova-gha-runner", "osnova.slot": "2"}}},
                    "gha-slot-3": {"Config": {"Labels": {"managed-by": "osnova-gha-runner", "osnova.slot": "9"}}},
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
            with open(state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            args = sys.argv[1:]
            if args[:2] == ["container", "inspect"]:
                name = args[2]
                if name not in state["containers"]:
                    sys.exit(1)
                print(json.dumps([state["containers"][name]]))
                sys.exit(0)
            if args[:2] == ["rm", "-f"]:
                name = args[2]
                state["containers"].pop(name, None)
                with open(state_path, "w", encoding="utf-8") as f:
                    json.dump(state, f)
                sys.exit(0)
            sys.exit(1)
            """
        ),
    )

    env = {**os.environ, "PATH": f"{shim_bin}:{os.environ['PATH']}", "FAKE_DOCKER_STATE": str(state_file)}

    # 1. Malformed and leading-zero slot numbers MUST be rejected by both scripts.
    for bad_slot in ("0", "01", "08", "010", "13", "-1", "1a", "abc"):
        r_rm = subprocess.run([str(rm_script), bad_slot], env=env, capture_output=True, text=True, check=False)
        assert r_rm.returncode != 0, f"rm-owned accepted bad slot {bad_slot!r}"
        r_jit = subprocess.run([str(jit_script), bad_slot], env=env, capture_output=True, text=True, check=False)
        assert r_jit.returncode != 0, f"jit-runner accepted bad slot {bad_slot!r}"

    # 2. Unowned container sharing name gha-slot-1 MUST NOT be deleted.
    r_unowned = subprocess.run([str(rm_script), "1"], env=env, capture_output=True, text=True, check=False)
    assert r_unowned.returncode != 0
    assert "refusing to remove" in r_unowned.stderr
    assert "gha-slot-1" in json.loads(state_file.read_text(encoding="utf-8"))["containers"]

    # 3. Container with mismatched osnova.slot label MUST NOT be deleted.
    r_mismatch = subprocess.run([str(rm_script), "3"], env=env, capture_output=True, text=True, check=False)
    assert r_mismatch.returncode != 0
    assert "gha-slot-3" in json.loads(state_file.read_text(encoding="utf-8"))["containers"]

    # 4. Properly owned container gha-slot-2 IS deleted cleanly.
    r_owned = subprocess.run([str(rm_script), "2"], env=env, capture_output=True, text=True, check=False)
    assert r_owned.returncode == 0, r_owned.stderr
    assert "gha-slot-2" not in json.loads(state_file.read_text(encoding="utf-8"))["containers"]

    # 5. Absent container exits 0 cleanly.
    r_absent = subprocess.run([str(rm_script), "4"], env=env, capture_output=True, text=True, check=False)
    assert r_absent.returncode == 0, r_absent.stderr


@POSIX_ONLY
def test_inventory_redacts_private_output_and_fails_on_denied_reads(tmp_path: Path) -> None:
    secret_tokens = [
        "ghp_SUPERSECRETTOKEN999999",
        "https://internal-secret.corp.example/hook?token=ABC123",
        "POSTGRES_PASSWORD=UltraSecretDbPass42",
        "SENSITIVE_ACCOUNT_EMAIL=ceo@private.example",
    ]
    trunk_yaml = textwrap.dedent(
        f"""\
        version: 0.1
        cli:
          endpoint: {secret_tokens[1]}
        merge:
          required_statuses:
            - lint
            - tests (ubuntu-latest)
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
          test:
            runs-on: ubuntu-latest
            services:
              postgres:
                image: postgres:16
                env:
                  {secret_tokens[2]}
            steps:
              - run: |
                  curl -H "Authorization: Bearer {secret_tokens[0]}" {secret_tokens[1]}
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
            if isinstance(resp, dict) and resp.get("__http_error__"):
                code = resp["__http_error__"]
                sys.stderr.write(f"gh: Resource not accessible by integration (HTTP {code})\\n")
                print(json.dumps({"message": "Resource not accessible by integration", "status": str(code)}))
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
                "billing_email": secret_tokens[3],
            },
            "orgs/osnova-gmbh/actions/runner-groups": {
                "runner_groups": [
                    {"id": 1, "name": "Default", "visibility": "all", "allows_public_repositories": True, "default": True},
                    {"id": 42, "name": "hetzner-private", "visibility": "selected", "allows_public_repositories": False, "default": False},
                ]
            },
            "orgs/osnova-gmbh/settings/billing/actions": {
                "total_minutes_used": 12000,
                "total_paid_minutes_used": 9000,
                "included_minutes": 3000,
                "minutes_used_breakdown": {"UBUNTU": 10000, "WINDOWS": 2000},
                "internal_account_note": secret_tokens[3],
            },
        }
        repos = ["agent-db", "cogit-library", "cogit-saas-migrate", "cogit-core", "cogit-app"]
        for idx, repo in enumerate(repos):
            cfg[f"repos/osnova-gmbh/{repo}"] = {
                "full_name": f"osnova-gmbh/{repo}",
                "private": True,
                "default_branch": "main",
            }
            if idx != 1:  # cogit-library has genuine 404 (no .trunk/trunk.yaml)
                cfg[f"repos/osnova-gmbh/{repo}/contents/.trunk/trunk.yaml"] = {
                    "content": base64.b64encode(trunk_yaml.encode("utf-8")).decode("ascii")
                }
            cfg[f"repos/osnova-gmbh/{repo}/contents/.github/workflows"] = [
                {"name": "ci.yml", "type": "file"}
            ]
            cfg[f"repos/osnova-gmbh/{repo}/contents/.github/workflows/ci.yml"] = {
                "content": base64.b64encode(workflow_yaml.encode("utf-8")).decode("ascii")
            }
        return cfg

    cfg_path = tmp_path / "gh_cfg.json"
    env = {**os.environ, "PATH": f"{shim_bin}:{os.environ['PATH']}", "FAKE_GH_CFG": str(cfg_path)}

    # 1. Happy path with genuine 404 on one repo's .trunk/trunk.yaml succeeds AND leaks zero secrets.
    cfg_path.write_text(json.dumps(make_happy_cfg()), encoding="utf-8")
    res_ok = subprocess.run([str(INVENTORY_SCRIPT), "osnova-gmbh"], env=env, capture_output=True, text=True, check=False)
    assert res_ok.returncode == 0, res_ok.stderr
    combined = res_ok.stdout + res_ok.stderr
    for leaked in secret_tokens:
        assert leaked not in combined, f"Secret leaked in inventory output: {leaked}"
    assert '"required_statuses": ["lint", "tests (ubuntu-latest)"]' in res_ok.stdout
    assert '"has_sudo_or_apt": true' in res_ok.stdout
    assert '"has_services": true' in res_ok.stdout
    assert '"has_docker_cmd": true' in res_ok.stdout

    # 2. Denied reads (HTTP 403 or redacted org plan: null) MUST fail closed (exit 1).
    denied_mutations = [
        ("redacted_org_plan", lambda c: c["orgs/osnova-gmbh"].update({"plan": None, "owned_private_repos": None})),
        ("runner_groups_403", lambda c: c.__setitem__("orgs/osnova-gmbh/actions/runner-groups", {"__http_error__": 403})),
        ("billing_403", lambda c: c.__setitem__("orgs/osnova-gmbh/settings/billing/actions", {"__http_error__": 403})),
        ("trunk_yaml_403", lambda c: c.__setitem__("repos/osnova-gmbh/agent-db/contents/.trunk/trunk.yaml", {"__http_error__": 403})),
        ("workflows_dir_403", lambda c: c.__setitem__("repos/osnova-gmbh/agent-db/contents/.github/workflows", {"__http_error__": 403})),
        ("workflow_file_403", lambda c: c.__setitem__("repos/osnova-gmbh/agent-db/contents/.github/workflows/ci.yml", {"__http_error__": 403})),
    ]
    for label, mutate in denied_mutations:
        cfg = make_happy_cfg()
        mutate(cfg)
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        res_denied = subprocess.run([str(INVENTORY_SCRIPT), "osnova-gmbh"], env=env, capture_output=True, text=True, check=False)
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
    _write_exec(shim_bin / "az", "#!/usr/bin/env bash\necho fake-hcloud-token\n")
    _write_exec(
        shim_bin / "hcloud",
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json, os, sys
            fw_path = os.environ["FAKE_FW_STATE"]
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
                print(json.dumps({"name": args[2], "locations": [{"name": "nbg1", "deprecation": None}, {"name": "hel1", "deprecation": None}]}))
                sys.exit(0)
            if args[:2] == ["server", "create"]:
                loc = args[args.index("--location") + 1]
                if loc == "nbg1":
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
        "HCLOUD_SSH_KEY": "owner-key",
    }

    # 1. Existing drifted firewall with inbound port 22 MUST fail closed without --reconcile-firewall.
    r_drift = subprocess.run([str(PROVISION_SCRIPT), "--types", "cx33", "--locations", "nbg1,hel1"], env=env, capture_output=True, text=True, check=False)
    assert r_drift.returncode != 0
    assert "unexpected inbound rules" in r_drift.stderr

    # 2. With --reconcile-firewall, rules are reconciled, nbg1 falls through to hel1, and console bootstrap steps are printed.
    r_ok = subprocess.run([str(PROVISION_SCRIPT), "--reconcile-firewall", "--types", "cx33", "--locations", "nbg1,hel1"], env=env, capture_output=True, text=True, check=False)
    assert r_ok.returncode == 0, r_ok.stderr
    assert "Reset Root Password" in r_ok.stdout
    assert "cloud-init status --wait" in r_ok.stdout
    assert "passwd -l root" in r_ok.stdout
    reconciled = json.loads(fw_state.read_text(encoding="utf-8"))
    assert all(rule["direction"] != "in" for rule in reconciled["rules"])

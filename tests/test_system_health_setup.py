"""Execute installation fragments against disposable files, with no system changes."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
LINUX = ROOT / "deploy" / "linux"
pytestmark = pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="Linux setup script")


def fragment(start, end):
    script = (LINUX / "setup-server.sh").read_text()
    return script.split(start, 1)[1].split(end, 1)[0]


def swap_setup(tmp_path, *, active="", existing=None):
    (tmp_path / "etc" / "sysctl.d").mkdir(parents=True, exist_ok=True)
    (tmp_path / "etc" / "fstab").touch()
    (tmp_path / "active").write_text(active)
    if existing is not None:
        (tmp_path / "swapfile").write_text(existing)
    code = fragment('step "swap on machines without swap"', 'step "SSH: keys only"')
    for path in ("/etc/sysctl.d/90-board-swap.conf", "/etc/fstab", "/swapfile"):
        code = code.replace(path, str(tmp_path / path.lstrip("/")))
    # Real filesystem writes and script control flow; privileged commands only record their calls.
    helpers = r"""
set -euo pipefail
df() { printf 'Filesystem 1-blocks Used Available Capacity Mounted\ndisk 9999999999 1 6442450944 1%% /\n'; }
fallocate() { printf 'allocate %s\n' "$*" >> "$TEST_ROOT/calls"; truncate -s "$2" "$3"; }
mkswap() { printf 'format\n' >> "$TEST_ROOT/calls"; touch "$TEST_ROOT/formatted"; }
blkid() { test -f "$TEST_ROOT/formatted" && printf swap; }
swapon() {
    if [ "$1" = '--show=NAME' ]; then cat "$TEST_ROOT/active";
    else printf '%s\n' "$1" > "$TEST_ROOT/active"; printf 'enable swap\n' >> "$TEST_ROOT/calls"; fi
}
sysctl() { cat "$2"; printf 'sysctl\n' >> "$TEST_ROOT/calls"; }
"""
    return subprocess.run(["bash", "-c", helpers + code], env=dict(os.environ, TEST_ROOT=str(tmp_path)),
                          capture_output=True, text=True, timeout=10)


def test_swapless_setup_creates_persistent_four_gb_swap_and_is_repeatable(tmp_path):
    first = swap_setup(tmp_path)
    assert first.returncode == 0, first.stderr
    swapfile = tmp_path / "swapfile"
    assert swapfile.stat().st_size == 4 * 1024 ** 3
    assert swapfile.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "etc/fstab").read_text().splitlines() == [f"{swapfile} none swap sw 0 0"]
    assert (tmp_path / "etc/sysctl.d/90-board-swap.conf").read_text() == "vm.swappiness=10\n"
    before = (tmp_path / "calls").read_text()
    second = swap_setup(tmp_path, active=str(swapfile))
    assert second.returncode == 0, second.stderr
    assert (tmp_path / "calls").read_text() == before
    # An interrupted install can reuse a recognized swap area without formatting it again.
    third = swap_setup(tmp_path)
    assert third.returncode == 0, third.stderr
    assert (tmp_path / "calls").read_text().count("format\n") == 1
    assert len((tmp_path / "etc/fstab").read_text().splitlines()) == 1


def test_existing_swap_is_preserved_and_unknown_file_is_never_overwritten(tmp_path):
    result = swap_setup(tmp_path, active="/existing-swap", existing="unrelated")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "swapfile").read_text() == "unrelated"
    assert not (tmp_path / "calls").exists()
    refused = swap_setup(tmp_path)
    assert refused.returncode != 0 and "left untouched" in refused.stderr
    assert (tmp_path / "swapfile").read_text() == "unrelated"


def test_service_setup_preserves_the_unified_board_service(tmp_path):
    code = fragment('step "service and relay command"', 'for _ in $(seq 1 30)')
    for path in ("/etc/", "/usr/local/bin/"):
        code = code.replace(path, str(tmp_path / path.strip("/")) + "/")
    (tmp_path / "etc/systemd/system").mkdir(parents=True)
    (tmp_path / "usr/local/bin").mkdir(parents=True)
    helpers = '\n'.join([
        "set -euo pipefail", "D=" + shlex.quote(str(LINUX)), "BH=" + shlex.quote(str(tmp_path / "home")),
        'systemctl() { printf "%s\\n" "$*" >> "$TEST_ROOT/calls"; }',
    ]) + "\n"
    done = subprocess.run(["bash", "-c", helpers + code], env=dict(os.environ, TEST_ROOT=str(tmp_path)),
                          text=True, capture_output=True, timeout=10)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "calls").read_text().splitlines() == [
        "daemon-reload", "enable board", "restart board",
    ]
    units = tmp_path / "etc/systemd/system"
    unit = (units / "board.service").read_text()
    assert "@BOARD_HOME@" not in unit
    assert "Environment=BOARD_SPLIT_DAEMONS=1" not in unit
    assert "WantedBy=multi-user.target" in unit
    assert "KillMode=process" in unit
    assert sorted(p.name for p in units.iterdir()) == ["board.service"]


def test_setup_syntax_and_automatic_reboot_setting():
    script = LINUX / "setup-server.sh"
    done = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, timeout=10)
    assert done.returncode == 0, done.stderr
    text = script.read_text()
    assert 'Unattended-Upgrade::Automatic-Reboot "false";' in text
    assert 'Automatic-Reboot "true"' not in text

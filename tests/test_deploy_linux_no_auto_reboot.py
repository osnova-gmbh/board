"""Nothing under deploy/linux may let unattended-upgrades reboot a server that is running agents.

A plain text scan, so it runs on any platform without apt: every file below deploy/linux, at any depth,
is read and each apt setting for automatic reboots is checked.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LINUX = ROOT / "deploy/linux"

# `Automatic-Reboot "true";`, `Unattended-Upgrade::Automatic-Reboot-WithUsers 1;` or the same key inside a block.
REBOOT_FLAG = re.compile(r'Automatic-Reboot(?:-WithUsers)?(?![-\w])\s+"?([^";\s]*)"?', re.I)
REBOOT_TIME = re.compile(r"Automatic-Reboot-Time(?![-\w])", re.I)
OFF = {"false", "0", "no", "off"}


def _deploy_files():
    for path in sorted(LINUX.rglob("*")):
        if path.is_file():
            try:
                yield path, path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue


def _reboot_violations():
    found = []
    for path, text in _deploy_files():
        where = path.relative_to(ROOT).as_posix()
        for match in REBOOT_FLAG.finditer(text):
            if match.group(1).lower() not in OFF:
                found.append(f"{where}: {match.group(0).strip()}")
        for match in REBOOT_TIME.finditer(text):
            found.append(f"{where}: schedules a reboot ({match.group(0)})")
    return found


def test_deploy_linux_never_enables_unattended_reboots():
    assert _reboot_violations() == []


def test_the_reboot_scan_sees_the_settings_setup_writes():
    """The scan must actually reach setup-server.sh's fragment, or an empty result proves nothing."""
    settings = [(path.name, m.group(0)) for path, text in _deploy_files() for m in REBOOT_FLAG.finditer(text)]
    assert ("setup-server.sh", 'Automatic-Reboot "false"') in settings
    assert ("setup-server.sh", 'Automatic-Reboot-WithUsers "false"') in settings

"""Tracked files must not carry absolute paths under a user's home folder (C:\\Users\\<name>, /home/<name>,
/Users/<name>, /c/Users/<name>). Use a placeholder (the name "person"), a path relative to the repository, or derive
it at run time (Path.home(), an environment variable)."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEP = r"[\\/]+"
NAME = r"""[^\\/\s"'`,);:|]+"""
# built from parts so that this file does not match its own scan
HOME_PATH = re.compile(
    r"(?:(?<![A-Za-z])[A-Za-z]:" + SEP + "Users" + SEP + "|(?<![A-Za-z0-9_.-])/[a-z]/Users/"
    r"|(?<![A-Za-z0-9_.-])/Users/|(?<![A-Za-z0-9_.-])/ho" + "me/)(?P<name>" + NAME + ")")
PLACEHOLDER = re.compile(r"^(person|\.\.\.|<.*>|%.*%|\$.*|\{.*\}|\*)$|^[^A-Za-z0-9]")


def tracked_files():
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True).stdout
    return [f for f in out.decode("utf-8").split("\0") if f and (ROOT / f).is_file()]


def hits(text):
    return [m.group(0) for m in HOME_PATH.finditer(text) if not PLACEHOLDER.match(m.group("name"))]


def test_pattern_recognises_home_paths_and_placeholders():
    drive = "C:" + "\\" + "Users" + "\\"
    assert hits(drive + "someone" + "\\x")
    assert hits("/ho" + "me/someone/x")
    assert hits("/Us" + "ers/someone/x")
    assert hits("/c/Us" + "ers/someone/x")
    assert not hits(drive + "person" + "\\x")
    assert not hits("/ho" + "me/person/x")
    assert not hits(drive + "%USERNAME%")
    assert not hits("/ho" + "me/<user>/x")
    assert not hits("/ho" + "me/$USER/x")


def test_tracked_files_have_no_home_folder_paths():
    found = {}
    for name in tracked_files():
        try:
            text = (ROOT / name).read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue
        bad = hits(text)
        if bad:
            found[name] = len(bad)
    assert not found, f"home-folder paths in tracked files (count per file): {found}"

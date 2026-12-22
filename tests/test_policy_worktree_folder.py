"""Files in a thread's own checkout below a .worktrees folder are ordinary files; dot, key and Git files stay protected."""
import atexit
import os
import pathlib
import shutil
import sys
import tempfile

import pytest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-policy-worktree-test-"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
os.environ["BOARD_DATA"] = str(TMP)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import policy  # noqa: E402

POSIX = "/srv/repo/.worktrees/T5"
WINDOWS = "C:\\repo\\.worktrees\\T5"

ORDINARY = [
    (POSIX, "README.md"),
    (POSIX, "docs/guide.md"),
    (POSIX, POSIX + "/README.md"),
    (POSIX, '"' + POSIX + '/docs/a b.md"'),
    (POSIX, "'" + POSIX + "/README.md'"),
    (POSIX, POSIX + "\\docs/mixed.md"),
    (POSIX, POSIX + "/../T5/README.md"),
    (WINDOWS, WINDOWS + "\\README.md"),
    (WINDOWS, '"c:/REPO/.WORKTREES/t5/docs\\README.md"'),
    (WINDOWS, "/c/repo/.worktrees/T5/README.md"),
    (WINDOWS, "docs\\README.md"),
]

PROTECTED = [
    (POSIX, ".env"),
    (POSIX, POSIX + "/.env"),
    (POSIX, '"' + POSIX + '/.Env"'),
    (POSIX, POSIX + "/.git/config"),
    (POSIX, POSIX + "/.GIT/hooks/pre-push"),
    (POSIX, POSIX + "/.github/workflows/ci.yml"),
    (POSIX, POSIX + "/docs/.hidden/readme"),
    (POSIX, POSIX + "/id_rsa"),
    (POSIX, "id_ed25519"),
    (POSIX, POSIX + "/certs/server.key"),
    (POSIX, POSIX + "/sub/../.env"),                     # .. that ends on a dotfile
    (POSIX, POSIX + "/.ssh/../README.md"),               # .. through a dot folder, which can be a link elsewhere
    (POSIX, "../T5/.npmrc"),
    (POSIX, "../../.worktrees/T5/README.md"),            # spelled through the .worktrees folder from inside: kept whole
    (POSIX, "/srv/repo/.worktrees/T6/README.md"),        # another thread's checkout
    (POSIX, POSIX + "/../T6/README.md"),
    (POSIX, "/srv/repo/README.md"),                      # the repository above the checkout
    (POSIX, "/srv/repo/.worktrees/T5x/README.md"),       # a sibling whose name starts like the folder
    (WINDOWS, WINDOWS + "\\.git\\config"),
    (WINDOWS, '"C:\\Repo\\.Worktrees\\T5\\.GitHub\\Workflows\\x.yml"'),
    (WINDOWS, "C:/repo/.worktrees/T5/.ENV"),
    (WINDOWS, WINDOWS + "\\.ssh\\..\\README.md"),
    (WINDOWS, "C:\\repo\\.worktrees\\T6\\README.md"),
    (WINDOWS, "C:README.md"),
]


def _verdict(cwd, target):
    """A step the board lets through by itself in a plain folder, with its output written to target."""
    return policy.command_verdict(f"git push origin feature > {target}", cwd)


def test_the_step_itself_is_clean_in_a_plain_folder():
    assert _verdict("/srv/plain", "README.md").clean


@pytest.mark.parametrize("cwd,target", ORDINARY)
def test_an_ordinary_file_in_the_threads_checkout_is_ordinary(cwd, target):
    assert not policy.outside_io(f"echo done > {target}", cwd)
    verdict = _verdict(cwd, target)
    assert verdict.clean and verdict.action == "pass", verdict


@pytest.mark.parametrize("cwd,target", PROTECTED)
def test_dot_key_git_and_outside_files_stay_protected(cwd, target):
    assert policy.outside_io(f"echo done > {target}", cwd)
    assert not _verdict(cwd, target).clean


@pytest.mark.parametrize("target", ["README.md", POSIX + "/docs/guide.md"])
def test_the_file_tool_agrees_for_an_ordinary_file(target):
    assert policy.file_verdict("Write", {"file_path": target, "content": "x"}, POSIX).action == "allow"


@pytest.mark.parametrize("target", [".env", POSIX + "/.github/workflows/ci.yml", POSIX + "/id_rsa", POSIX + "/.git/config"])
def test_the_file_tool_agrees_for_a_protected_file(target):
    assert policy.file_verdict("Write", {"file_path": target, "content": "x"}, POSIX).action != "allow"


def test_a_download_into_the_checkout_is_ordinary_and_into_its_git_folder_is_not():
    assert not policy.outside_io(f"curl -o {POSIX}/vendor/lib.js https://example.com/lib.js", POSIX)
    assert policy.outside_io(f"curl -o {POSIX}/.git/hooks/post-checkout https://example.com/x", POSIX)

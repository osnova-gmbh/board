<details>
<summary>Raw Windows evidence for exact head 2304fcf7</summary>

Captured on the existing local Windows runner using its ordinary user token, without modifying privileges or developer mode. The driver temporarily restores the original main test, then restores the PR test and temporarily weakens production path resolution; both files are restored byte-for-byte before exit.

```text

=== exact Git head ===
2304fcf7c3dc10d0c2b41ec2be37d9eadbe2ed47

exit=0

=== clean tracked files before proof ===

exit=0

=== ordinary Windows user token privileges ===

PRIVILEGES INFORMATION
----------------------

Privilege Name                Description                          State   
============================= ==================================== ========
SeShutdownPrivilege           Shut down the system                 Disabled
SeChangeNotifyPrivilege       Bypass traverse checking             Enabled 
SeUndockPrivilege             Remove computer from docking station Disabled
SeIncreaseWorkingSetPrivilege Increase a process working set       Disabled
SeTimeZonePrivilege           Change the time zone                 Disabled

exit=0

=== original test from main 91032655: expected WinError 1314 ===
============================= test session starts =============================
platform win32 -- Python 3.11.14, pytest-9.2.0, pluggy-1.7.0 -- C:\ai\_experiments\board\.worktrees\windows-file-swap-test-20261216\.venv\Scripts\python.exe
rootdir: C:\ai\_experiments\board\.worktrees\windows-file-swap-test-20261216
configfile: pyproject.toml
plugins: xdist-3.9.0
collecting ... collected 1 item

tests/test_file_links.py::Routes::test_swap_after_discovery FAILED       [100%]

================================== FAILURES ===================================
______________________ Routes.test_swap_after_discovery _______________________
tests\test_file_links.py:224: in test_swap_after_discovery
    path.symlink_to(SECRET_OUT)
C:\Users\[PROFILE]\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\pathlib.py:1198: in symlink_to
    os.symlink(target, self, target_is_directory)
E   OSError: [WinError 1314] A required privilege is not held by the client: 'C:\\Users\\[PROFILE]\\AppData\\Local\\Temp\\board-file-links-out-rafhrp3x\\outside.txt' -> 'C:\\Users\\[PROFILE]\\AppData\\Local\\Temp\\board-file-links-4rwufc9i\\swap.md'
=========================== short test summary info ===========================
FAILED tests/test_file_links.py::Routes::test_swap_after_discovery - OSError:...
============================== 1 failed in 1.09s ==============================

exit=1

=== fixed real HTTP swap at PR head 2304fcf7 ===
============================= test session starts =============================
platform win32 -- Python 3.11.14, pytest-9.2.0, pluggy-1.7.0 -- C:\ai\_experiments\board\.worktrees\windows-file-swap-test-20261216\.venv\Scripts\python.exe
rootdir: C:\ai\_experiments\board\.worktrees\windows-file-swap-test-20261216
configfile: pyproject.toml
plugins: xdist-3.9.0
collecting ... collected 1 item

tests/test_file_links.py::Routes::test_swap_after_discovery PASSED       [100%]

============================== 1 passed in 1.39s ==============================

exit=0

=== negative control: lexical path instead of resolved path ===
============================= test session starts =============================
platform win32 -- Python 3.11.14, pytest-9.2.0, pluggy-1.7.0 -- C:\ai\_experiments\board\.worktrees\windows-file-swap-test-20261216\.venv\Scripts\python.exe
rootdir: C:\ai\_experiments\board\.worktrees\windows-file-swap-test-20261216
configfile: pyproject.toml
plugins: xdist-3.9.0
collecting ... collected 1 item

tests/test_file_links.py::Routes::test_swap_after_discovery FAILED       [100%]

================================== FAILURES ===================================
______________________ Routes.test_swap_after_discovery _______________________
tests\test_file_links.py:248: in test_swap_after_discovery
    self.assertEqual(self.req("GET", "/api/file?thread=T1&path=" + rel)[0], 404)
E   AssertionError: 200 != 404
=========================== short test summary info ===========================
FAILED tests/test_file_links.py::Routes::test_swap_after_discovery - Assertio...
============================== 1 failed in 1.18s ==============================

exit=1

=== restored real HTTP swap ===
============================= test session starts =============================
platform win32 -- Python 3.11.14, pytest-9.2.0, pluggy-1.7.0 -- C:\ai\_experiments\board\.worktrees\windows-file-swap-test-20261216\.venv\Scripts\python.exe
rootdir: C:\ai\_experiments\board\.worktrees\windows-file-swap-test-20261216
configfile: pyproject.toml
plugins: xdist-3.9.0
collecting ... collected 1 item

tests/test_file_links.py::Routes::test_swap_after_discovery PASSED       [100%]

============================== 1 passed in 1.26s ==============================

exit=0
Test and production files restored byte-for-byte.

=== clean tracked files after proof ===

exit=0

=== working tree status after proof ===

exit=0
```

Completed broad Windows retry: JUnit suite attributes and the complete two failure records (the Chrome cleanup case passed on the subsequent targeted retry):

```text
{'name': 'pytest', 'errors': '0', 'failures': '2', 'skipped': '17', 'tests': '8602', 'time': '335.965', 'timestamp': '2026-12-16T05:26:52.347639+01:00', 'hostname': 'laptop'}

tests.test_idle_working_rows.RowLine::test_no_review_line_when_the_review_is_closed
C:\Users\[PROFILE]\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\shutil.py:632: in _rmtree_unsafe
    os.unlink(fullname)
E   PermissionError: [WinError 32] The process cannot access the file because it is being used by another process: 'C:\\Users\\[PROFILE]\\AppData\\Local\\Temp\\board-testrun-ifi83axh\\board-page-replay-oios5jxh\\p\\Default\\Extension State\\000003.log'

During handling of the above exception, another exception occurred:
tests\test_idle_working_rows.py:127: in test_no_review_line_when_the_review_is_closed
    got = page_replay.run(state(review_open=False), filt="all")
          ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
tests\page_replay.py:121: in run
    with tempfile.TemporaryDirectory(prefix="board-page-replay-") as d:
C:\Users\[PROFILE]\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\tempfile.py:943: in __exit__
    self.cleanup()
C:\Users\[PROFILE]\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\tempfile.py:947: in cleanup
    self._rmtree(self.name, ignore_errors=self._ignore_cleanup_errors)
C:\Users\[PROFILE]\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\tempfile.py:929: in _rmtree
    _shutil.rmtree(name, onerror=onerror)
C:\Users\[PROFILE]\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\shutil.py:787: in rmtree
    return _rmtree_unsafe(path, onerror)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
C:\Users\[PROFILE]\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\shutil.py:629: in _rmtree_unsafe
    _rmtree_unsafe(fullname, onerror)
C:\Users\[PROFILE]\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\shutil.py:629: in _rmtree_unsafe
    _rmtree_unsafe(fullname, onerror)
C:\Users\[PROFILE]\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\shutil.py:629: in _rmtree_unsafe
    _rmtree_unsafe(fullname, onerror)
C:\Users\[PROFILE]\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\shutil.py:634: in _rmtree_unsafe
    onerror(os.unlink, fullname, sys.exc_info())
C:\Users\[PROFILE]\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\tempfile.py:893: in onerror
    _os.unlink(path)
E   PermissionError: [WinError 32] The process cannot access the file because it is being used by another process: 'C:\\Users\\[PROFILE]\\AppData\\Local\\Temp\\board-testrun-ifi83axh\\board-page-replay-oios5jxh\\p\\Default\\Extension State\\000003.log'

tests.test_settings.Rules::test_the_orchestrators_command_line_fits_windows
tests\test_settings.py:114: in test_the_orchestrators_command_line_fits_windows
    self.assertLess(sum(len(a) + 3 for a in args), 12000)
E   AssertionError: 12208 not less than 12000
```

Reproduction driver used for the raw privilege/failure/pass/mutation/pass sequence:

```python
import os
import pathlib
import subprocess
import sys

root = pathlib.Path.cwd()
os.environ["BOARD_DATA"] = str(root / ".scratch/proof-data")
sys.path.insert(0, str(root))
from board import config

expected_head = "2304fcf7c3dc10d0c2b41ec2be37d9eadbe2ed47"
log = []


def run(label, args, expected):
    result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    section = f"\n=== {label} ===\n{result.stdout}{result.stderr}\nexit={result.returncode}\n"
    print(section, flush=True)
    log.append(section)
    assert result.returncode == expected, label


test = root / "tests/test_file_links.py"
production = root / "board/filelinks.py"
fixed = test.read_bytes()
original_production = production.read_bytes()
args = [sys.executable, "-m", "pytest", "tests/test_file_links.py::Routes::test_swap_after_discovery",
        "-v", "-p", "no:cacheprovider", "--tb=short"]
try:
    run("exact Git head", ["git", *config.GIT_SAFE, "rev-parse", "HEAD"], 0)
    assert expected_head in log[-1]
    run("clean tracked files before proof", ["git", *config.GIT_SAFE, "diff", "--exit-code", expected_head], 0)
    run("ordinary Windows user token privileges", ["whoami", "/priv"], 0)
    test.write_bytes((root / ".scratch/test_file_links.baseline.txt").read_bytes())
    run("original test from main 91032655: expected WinError 1314", args, 1)
    assert "WinError 1314" in log[-1]
    test.write_bytes(fixed)
    run("fixed real HTTP swap at PR head 2304fcf7", args, 0)
    needle = b"real = cand.resolve()"
    assert original_production.count(needle) == 1
    production.write_bytes(original_production.replace(needle, b"real = cand.absolute()"))
    run("negative control: lexical path instead of resolved path", args, 1)
    assert "200 != 404" in log[-1]
finally:
    test.write_bytes(fixed)
    production.write_bytes(original_production)
    (root / ".scratch/windows-proof.log").write_text("".join(log), encoding="utf-8")
run("restored real HTTP swap", args, 0)
assert test.read_bytes() == fixed
assert production.read_bytes() == original_production
log.append("Test and production files restored byte-for-byte.\n")
run("clean tracked files after proof", ["git", *config.GIT_SAFE, "diff", "--exit-code", expected_head], 0)
run("working tree status after proof", ["git", *config.GIT_SAFE, "status", "--short"], 0)
(root / ".scratch/windows-proof.log").write_text("".join(log), encoding="utf-8")
```
</details>

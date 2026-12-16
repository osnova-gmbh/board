`Routes.test_swap_after_discovery` failed before its access-denial assertions on Windows accounts without symlink privilege (`WinError 1314` at `path.symlink_to(SECRET_OUT)`). It now discovers and reads a safe artifact, then redirects its parent through a real directory junction on Windows. POSIX retains a file symlink swap. Both constructions resolve to a disposable file outside the permitted root and must return HTTP 404 without upstream calls.

Only `tests/test_file_links.py` changes. Production code and prompts are unchanged. The test verifies `path.resolve(strict=True) == target`, retains `self.assertEqual(CALLS, [])`, and removes its link non-recursively before cleaning the two owned fixture directories. The outside target's contents must remain intact after link removal.

Validation on an unprivileged Windows account (Python 3.11.14, no `SeCreateSymbolicLinkPrivilege`):

- Unmodified-main reproduction: the original case fails with WinError 1314.
- Updated file-link suite plus both existing policy junction cases: 13 passed, one pre-existing symlink-only test skipped. The repaired swap case ran and passed.
- Mutation experiment: temporarily replacing `real = cand.resolve()` with `real = cand.absolute()` in the real access check makes this HTTP test fail with `AssertionError: 200 != 404`; the production file was restored byte-for-byte before other tests and commit.
- Ruff 0.17.7, mypy for Windows and Linux, JavaScript syntax, encoding, and strict telemetry checks passed.

- Local Playwright browser suite: 36 passed.
- [PR CI](https://github.com/osnova-gmbh/board/actions/runs/49717238078): green.
- [Full exact-head checks](https://github.com/osnova-gmbh/board/actions/runs/49717569334) on `2304fcf7c3dc10d0c2b41ec2be37d9eadbe2ed47`: green, including all Ubuntu shards, Windows smoke tests, browsers, lint and both type-check platforms. Unlike the PR path-filtered run, the dispatched run executes the Windows and browser jobs.

The broad local Windows suite initially encountered command-sandbox Chrome permission failures. Retrying outside that sandbox with the declared Windows dependencies installed completed with 3,841 passed, 11 skipped, 6 xfailed, 4,742 subtests passed, and two unrelated failures: `test_idle_working_rows.py::RowLine::test_no_review_line_when_the_review_is_closed` (Chrome profile log still open during cleanup, WinError 32) and `test_settings.py::Rules::test_the_orchestrators_command_line_fits_windows` (12,208 versus 12,000). The Chrome case passed on a bounded targeted retry alongside the file-link suite (12 passed, one pre-existing symlink-only skip). The command-budget test has a separate fix in progress; neither file was changed here.

The repaired swap case also passes on the ordinary Windows user token outside the command sandbox, whose privilege list has no `SeCreateSymbolicLinkPrivilege`.

<details>
<summary>Sanitized Windows evidence for exact head 2304fcf7</summary>

Local profile/worktree roots and host identifiers are explicitly redacted; all outcomes and exit codes are unchanged. Originals are retained locally. Captured on the existing local Windows runner using its ordinary user token, without modifying privileges or developer mode. The driver temporarily restores the original main test, then restores the PR test and temporarily weakens production path resolution; both files are restored byte-for-byte before exit.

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
platform win32 -- Python 3.11.14, pytest-9.2.0, pluggy-1.7.0 -- <WORKTREE>\.venv\Scripts\python.exe
rootdir: <WORKTREE>
configfile: pyproject.toml
plugins: xdist-3.9.0
collecting ... collected 1 item

tests/test_file_links.py::Routes::test_swap_after_discovery FAILED       [100%]

================================== FAILURES ===================================
______________________ Routes.test_swap_after_discovery _______________________
tests\test_file_links.py:224: in test_swap_after_discovery
    path.symlink_to(SECRET_OUT)
<USERPROFILE>\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\pathlib.py:1198: in symlink_to
    os.symlink(target, self, target_is_directory)
E   OSError: [WinError 1314] A required privilege is not held by the client: '<USERPROFILE>\\AppData\\Local\\Temp\\board-file-links-out-rafhrp3x\\outside.txt' -> '<USERPROFILE>\\AppData\\Local\\Temp\\board-file-links-4rwufc9i\\swap.md'
=========================== short test summary info ===========================
FAILED tests/test_file_links.py::Routes::test_swap_after_discovery - OSError:...
============================== 1 failed in 1.09s ==============================

exit=1

=== fixed real HTTP swap at PR head 2304fcf7 ===
============================= test session starts =============================
platform win32 -- Python 3.11.14, pytest-9.2.0, pluggy-1.7.0 -- <WORKTREE>\.venv\Scripts\python.exe
rootdir: <WORKTREE>
configfile: pyproject.toml
plugins: xdist-3.9.0
collecting ... collected 1 item

tests/test_file_links.py::Routes::test_swap_after_discovery PASSED       [100%]

============================== 1 passed in 1.39s ==============================

exit=0

=== negative control: lexical path instead of resolved path ===
============================= test session starts =============================
platform win32 -- Python 3.11.14, pytest-9.2.0, pluggy-1.7.0 -- <WORKTREE>\.venv\Scripts\python.exe
rootdir: <WORKTREE>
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
platform win32 -- Python 3.11.14, pytest-9.2.0, pluggy-1.7.0 -- <WORKTREE>\.venv\Scripts\python.exe
rootdir: <WORKTREE>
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
{'name': 'pytest', 'errors': '0', 'failures': '2', 'skipped': '17', 'tests': '8602', 'time': '335.965', 'timestamp': '2026-12-16T05:26:52.347639+01:00', 'hostname': '<HOSTNAME>'}

tests.test_idle_working_rows.RowLine::test_no_review_line_when_the_review_is_closed
<USERPROFILE>\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\shutil.py:632: in _rmtree_unsafe
    os.unlink(fullname)
E   PermissionError: [WinError 32] The process cannot access the file because it is being used by another process: '<USERPROFILE>\\AppData\\Local\\Temp\\board-testrun-ifi83axh\\board-page-replay-oios5jxh\\p\\Default\\Extension State\\000003.log'

During handling of the above exception, another exception occurred:
tests\test_idle_working_rows.py:127: in test_no_review_line_when_the_review_is_closed
    got = page_replay.run(state(review_open=False), filt="all")
          ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
tests\page_replay.py:121: in run
    with tempfile.TemporaryDirectory(prefix="board-page-replay-") as d:
<USERPROFILE>\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\tempfile.py:943: in __exit__
    self.cleanup()
<USERPROFILE>\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\tempfile.py:947: in cleanup
    self._rmtree(self.name, ignore_errors=self._ignore_cleanup_errors)
<USERPROFILE>\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\tempfile.py:929: in _rmtree
    _shutil.rmtree(name, onerror=onerror)
<USERPROFILE>\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\shutil.py:787: in rmtree
    return _rmtree_unsafe(path, onerror)
           ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
<USERPROFILE>\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\shutil.py:629: in _rmtree_unsafe
    _rmtree_unsafe(fullname, onerror)
<USERPROFILE>\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\shutil.py:629: in _rmtree_unsafe
    _rmtree_unsafe(fullname, onerror)
<USERPROFILE>\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\shutil.py:629: in _rmtree_unsafe
    _rmtree_unsafe(fullname, onerror)
<USERPROFILE>\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\shutil.py:634: in _rmtree_unsafe
    onerror(os.unlink, fullname, sys.exc_info())
<USERPROFILE>\AppData\Roaming\uv\python\cpython-3.11.14-windows-x86_64-none\Lib\tempfile.py:893: in onerror
    _os.unlink(path)
E   PermissionError: [WinError 32] The process cannot access the file because it is being used by another process: '<USERPROFILE>\\AppData\\Local\\Temp\\board-testrun-ifi83axh\\board-page-replay-oios5jxh\\p\\Default\\Extension State\\000003.log'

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

<details>
<summary>Sanitized evidence index and complete combined targeted retry</summary>

```json
{
  "head": "2304fcf7c3dc10d0c2b41ec2be37d9eadbe2ed47",
  "baseline": "91032655ddfe62443f433927eaecee20fc926b2b",
  "generated_at_utc": "2026-12-16T04:46:01.030681+00:00",
  "timing_limit": "Only JUnit retains its suite timestamp/duration; file modification times below are metadata, not execution timestamps.",
  "source_provenance": {
    "tests/test_file_links.py": {
      "git_blob_at_head": "1681a81ef6385e34147e7df95e827793bdeaaae6",
      "local_bytes_sha256_after_restore": "5d0ae321143e72f4cca8f68e5ebe00edaaf361cfabb784323faa6d4485f2344a"
    },
    "board/filelinks.py": {
      "git_blob_at_head": "0e4c8554b05dfe9ad282e649a9434bb135c5d6cc",
      "local_bytes_sha256_after_restore": "2a65b6de63b1132e55e977f257d05ac16ded88e2543a67bd085ac8203901a1be"
    }
  },
  "transcripts": [
    {
      "original_local_path": ".scratch/windows-proof.log",
      "sanitized_path": ".scratch/windows-proof.sanitized.log",
      "original_sha256": "c807a5a53303ca35e0325382adb684a3d4f8dd4b7d2c30184787dcc03aadcead",
      "sanitized_sha256": "792e3955bad71a26e0db9d981262ac203078e94078638561da826985eca7974f",
      "original_file_mtime_utc": "2026-12-16T04:37:55.339951+00:00"
    },
    {
      "original_local_path": ".scratch/windows-full.retained.txt",
      "sanitized_path": ".scratch/windows-full.sanitized.txt",
      "original_sha256": "08d41f41b9a60bd4ef66602d521f26928f148db01588d94d40cf77ebabf00927",
      "sanitized_sha256": "3c7c8904932555b0f5dcb097f3169cd385c2c2646753edbf6c06cf8cfdc0d86c",
      "original_file_mtime_utc": "2026-12-16T04:46:01.029680+00:00"
    },
    {
      "original_local_path": ".scratch/windows-targeted.raw.log",
      "sanitized_path": ".scratch/windows-targeted.sanitized.log",
      "original_sha256": "28282bb2c3424c37a10d9f41d4016775b606cc14388ee80f71d83fe6db797d25",
      "sanitized_sha256": "c5b10e5e11e5b735bc88289d6b548fd85b27deb303df71ea7fc52dc5c977c936",
      "original_file_mtime_utc": "2026-12-16T04:45:23.383676+00:00"
    },
    {
      "original_local_path": ".scratch/windows_proof.py",
      "sanitized_path": ".scratch/windows_proof.sanitized.py",
      "original_sha256": "ce9e5911dff50917ca25c6606e762ec95240e760f2d22cf8218aef5522521d77",
      "sanitized_sha256": "8b89513c5055381617879fe8bee95ac1e2b5d25f3140d14a2b13f571ada32d97",
      "original_file_mtime_utc": "2026-12-16T04:37:39.841955+00:00"
    }
  ],
  "raw_junit_sha256": "cbc1927c0e2804a9396e25143de494407a1eeb116aa9d39ee6eae415609e07f2",
  "broad_revision_association": {
    "revision": "2304fcf7c3dc10d0c2b41ec2be37d9eadbe2ed47",
    "basis": "Retained tool history: this revision was committed/pushed before the broad retry; no tracked source edits occurred during that retry; later status/diff checks were clean.",
    "limit": "The original broad process did not emit a contemporaneous Git head/source hash stamp. This association is reconstructed from retained tool history, not represented as a recorded stamp.",
    "exit_status": 1,
    "command": ".venv/Scripts/python -m pytest tests --ignore=tests/browser -n 4 --dist loadfile --no-loadscope-reorder -q -p no:cacheprovider --tb=short --junitxml=.scratch/windows-full.xml"
  },
  "publication": "Only sanitized copies/excerpts are public. Original logs remain local."
}
```

```text

=== exact Git head ===
UTC start: 2026-12-16T04:45:18.357235+00:00
Command: ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=NUL", "-c", "diff.external=", "-c", "core.pager=cat", "-c", "submodule.recurse=false", "-c", "status.submoduleSummary=false", "-c", "gpg.program=false", "-c", "core.sshCommand=false", "-c", "credential.helper=", "--no-pager", "rev-parse", "HEAD"]
2304fcf7c3dc10d0c2b41ec2be37d9eadbe2ed47

exit=0
UTC end: 2026-12-16T04:45:18.407947+00:00

=== clean tracked files before retry ===
UTC start: 2026-12-16T04:45:18.408953+00:00
Command: ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=NUL", "-c", "diff.external=", "-c", "core.pager=cat", "-c", "submodule.recurse=false", "-c", "status.submoduleSummary=false", "-c", "gpg.program=false", "-c", "core.sshCommand=false", "-c", "credential.helper=", "--no-pager", "diff", "--exit-code", "2304fcf7c3dc10d0c2b41ec2be37d9eadbe2ed47"]

exit=0
UTC end: 2026-12-16T04:45:18.487355+00:00
SHA256 local bytes tests/test_file_links.py: 5d0ae321143e72f4cca8f68e5ebe00edaaf361cfabb784323faa6d4485f2344a
SHA256 local bytes board/filelinks.py: 2a65b6de63b1132e55e977f257d05ac16ded88e2543a67bd085ac8203901a1be

=== combined targeted Windows retry ===
UTC start: 2026-12-16T04:45:18.488360+00:00
Command: ["<WORKTREE>\\.venv\\Scripts\\python.exe", "-m", "pytest", "tests/test_idle_working_rows.py::RowLine::test_no_review_line_when_the_review_is_closed", "tests/test_file_links.py", "-v", "-p", "no:cacheprovider", "--tb=short"]
============================= test session starts =============================
platform win32 -- Python 3.11.14, pytest-9.2.0, pluggy-1.7.0 -- <WORKTREE>\.venv\Scripts\python.exe
rootdir: <WORKTREE>
configfile: pyproject.toml
plugins: xdist-3.9.0
collecting ... collected 13 items

tests/test_idle_working_rows.py::RowLine::test_no_review_line_when_the_review_is_closed PASSED [  7%]
tests/test_file_links.py::FileLinks::test_missing_and_outside_paths_are_no_links PASSED [ 15%]
tests/test_file_links.py::FileLinks::test_not_on_disk_comes_from_github_on_the_threads_branch_else_main PASSED [ 23%]
tests/test_file_links.py::FileLinks::test_paths_in_the_thread_folder_are_links PASSED [ 30%]
tests/test_file_links.py::FileLinks::test_read_gives_markdown_and_text PASSED [ 38%]
tests/test_file_links.py::FileLinks::test_secret_names PASSED            [ 46%]
tests/test_file_links.py::FileLinks::test_secrets_are_never_links PASSED [ 53%]
tests/test_file_links.py::FileLinks::test_symlinks_are_resolved_before_the_check SKIPPED [ 61%]
tests/test_file_links.py::Routes::test_check_and_read PASSED             [ 69%]
tests/test_file_links.py::Routes::test_only_the_users_page_reads_files PASSED [ 76%]
tests/test_file_links.py::Routes::test_policy_denials_never_reach_remote PASSED [ 84%]
tests/test_file_links.py::Routes::test_size_and_binary PASSED            [ 92%]
tests/test_file_links.py::Routes::test_swap_after_discovery PASSED       [100%]

======================== 12 passed, 1 skipped in 4.26s ========================

exit=0
UTC end: 2026-12-16T04:45:23.307666+00:00

=== clean tracked files after retry ===
UTC start: 2026-12-16T04:45:23.308675+00:00
Command: ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=NUL", "-c", "diff.external=", "-c", "core.pager=cat", "-c", "submodule.recurse=false", "-c", "status.submoduleSummary=false", "-c", "gpg.program=false", "-c", "core.sshCommand=false", "-c", "credential.helper=", "--no-pager", "diff", "--exit-code", "2304fcf7c3dc10d0c2b41ec2be37d9eadbe2ed47"]

exit=0
UTC end: 2026-12-16T04:45:23.383675+00:00
```
</details>

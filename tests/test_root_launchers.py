"""The one-line launchers at the board's root for the programs that moved to board/runners/.

A board updates itself while its runs go on: a board process started before the move still starts its runners (and
the cloud helper, and the fixture agent) by their old path at the root, and an old process may still import them by
their old module name. Each old path keeps one line that runs the moved file in its place: the same process, the same
arguments, the same exit; nothing else. The gates (board/gates/) need none: runs start them only from the runtime copy
the board makes at its start (agents.runtime), and a board started before the move keeps its own copy."""
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from board import cloudhelper, runs
from board.engines.caps import CAPS

LAUNCHED = ("antigravity_cloud_runner", "cloud_helper", "cloud_runner", "codex_cloud_runner", "codex_runner",
            "fatt_runner", "fixture_agent", "steer_runner")
LINE = ('globals().update(__import__("runpy").run_path(str(__import__("pathlib").Path(__file__).resolve().parent / "board" / '
        '"runners" / "{name}.py"), run_name=__name__))  # moved to board/runners/; this path stays for runs started before the move\n')

# a stand-in for the moved program: says what it got, then ends with its own exit code
STAND_IN = ("import json, pathlib, sys\n"
            "VALUE = 'from the moved file'\n"
            "def main():\n"
            "    print(json.dumps({'argv': sys.argv[1:], 'name': __name__, 'file': pathlib.Path(__file__).as_posix()}))\n"
            "    sys.exit(7)\n"
            "if __name__ == '__main__':\n"
            "    main()\n")


class Launchers(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="launchers-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_every_program_the_board_starts_by_path_keeps_a_launcher_at_its_old_path(self):
        started = {*(n[:-3] for n in runs.RUNNERS), *(c.runner[:-3] for c in CAPS.values()),
                   cloudhelper.SCRIPT[:-3], "fixture_agent"}
        self.assertEqual(sorted(started), sorted(LAUNCHED))
        for name in LAUNCHED:
            self.assertTrue((HERE / "board" / "runners" / f"{name}.py").is_file(), name)

    def test_each_launcher_is_the_one_line_that_forwards_and_nothing_else(self):
        for name in LAUNCHED:
            self.assertEqual((HERE / f"{name}.py").read_text(encoding="utf-8"), LINE.format(name=name), name)

    def test_a_launcher_runs_the_moved_file_with_the_same_arguments_and_exit(self):
        for name in LAUNCHED:
            home = self.tmp / name
            (home / "board" / "runners").mkdir(parents=True)
            shutil.copyfile(HERE / f"{name}.py", home / f"{name}.py")
            (home / "board" / "runners" / f"{name}.py").write_text(STAND_IN, encoding="utf-8")
            done = subprocess.run([sys.executable, "-I", str(home / f"{name}.py"), "run.json", "--x", "a b"],
                                  capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(done.returncode, 7, done.stderr)
            seen = json.loads(done.stdout)
            self.assertEqual(seen["argv"], ["run.json", "--x", "a b"])
            self.assertEqual(seen["name"], "__main__")
            self.assertTrue(seen["file"].endswith(f"board/runners/{name}.py"), seen["file"])

    def test_an_old_import_by_name_gets_the_moved_module_without_running_it(self):
        home = self.tmp / "import"
        (home / "board" / "runners").mkdir(parents=True)
        shutil.copyfile(HERE / "codex_runner.py", home / "codex_runner.py")
        (home / "board" / "runners" / "codex_runner.py").write_text(STAND_IN, encoding="utf-8")
        code = "import sys; sys.path.insert(0, sys.argv[1]); import codex_runner; print(codex_runner.VALUE)"
        done = subprocess.run([sys.executable, "-I", "-c", code, str(home)], capture_output=True, text=True, timeout=60,
                              check=False)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "from the moved file"), done.stderr)

    def test_the_real_launcher_starts_the_real_fixture_agent(self):
        # the fixture agent answers a plain prompt on stdin without any account: the same first event either way
        out = []
        for script in (HERE / "fixture_agent.py", HERE / "board" / "runners" / "fixture_agent.py"):
            done = subprocess.run([sys.executable, "-I", str(script), "--profile", "mixed", "--chaos", "none"],
                                  input="", capture_output=True, text=True, timeout=60, check=False, cwd=str(self.tmp))
            first = json.loads(done.stdout.splitlines()[0])
            out.append((done.returncode, first["event"], sorted(first["init"])))
        self.assertEqual(out[0], out[1])


class References(unittest.TestCase):
    """A launcher only forwards: what a reader is pointed at is the moved file, never the one-line launcher."""

    def test_no_markdown_link_points_at_a_root_launcher(self):
        names = "|".join(LAUNCHED)
        link = re.compile(r"\]\((?:\.\./)*(?:\./)?(?:" + names + r")\.py\b")
        listed = subprocess.run(["git", "-C", str(HERE), "ls-files", "*.md"], capture_output=True, text=True,
                                timeout=60, check=True).stdout.split()
        found = [f"{name}:{n}" for name in listed if (HERE / name).is_file()
                 for n, line in enumerate((HERE / name).read_text(encoding="utf-8", errors="replace").splitlines(), 1)
                 if link.search(line)]
        self.assertEqual(found, [])

    def test_a_moved_program_names_its_own_path_in_its_usage_lines(self):
        for name in LAUNCHED:
            text = (HERE / "board" / "runners" / f"{name}.py").read_text(encoding="utf-8")
            stale = re.findall(r"python -I (?:\./)?" + name + r"\.py\b", text)
            self.assertEqual(stale, [], name)


if __name__ == "__main__":
    unittest.main()

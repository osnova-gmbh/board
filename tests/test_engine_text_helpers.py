"""The text helpers the engine code shares (board/engines/text.py) and the git options (board/engines/git.py): they
import nothing from the board, and the board's old names are the same objects. Run:  python -I tests/test_engine_text_helpers.py
"""
import ast
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-engine-text-test-")
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests" / "fixtures" / "continuity"))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
import stand_in
from board import agents, config, peers, runs, textrules
from board.engines import base, codex, events, git, text


def board_imports(path: pathlib.Path) -> list[str]:
    """Every import in a file that reaches the board outside board/engines (a relative import of two dots or more, or
    `board.<x>` that is not `board.engines`)."""
    found: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            if node.level >= 2 or ((node.module or "").split(".")[0] == "board" and not (node.module or "").startswith("board.engines")):
                found.append(f"from {'.' * node.level}{node.module or ''}")
            elif node.level == 1 and not node.module:
                found.append("from . import " + ", ".join(a.name for a in node.names))
        elif isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] == "board" and not a.name.startswith("board.engines")]
    return found


class EngineTextHelpers(unittest.TestCase):
    def test_pure_modules_import_nothing_from_the_board(self) -> None:
        for name in ("text", "git", "events"):
            path = HERE / "board" / "engines" / f"{name}.py"
            self.assertEqual([i for i in board_imports(path) if i != "from . import wording"], [], name)

    def test_the_board_keeps_its_old_names(self) -> None:
        self.assertIs(textrules.short, text.short)
        self.assertIs(textrules.describe_tool, text.describe_tool)
        self.assertIs(textrules.usage_limit_at, text.usage_limit_at)
        self.assertEqual(config.GIT_SAFE, git.GIT_SAFE)
        self.assertIsNot(config.GIT_SAFE, git.GIT_SAFE)       # a caller that edits its list leaves the engines' alone

    def test_short_cuts_at_a_word_of_whitespace_and_marks_the_cut(self) -> None:
        self.assertEqual(text.short("a  b\n c"), "a b c")
        self.assertEqual(text.short(None), "")
        self.assertEqual(text.short("x" * 100, 10), "x" * 9 + "…")

    def test_describe_tool_says_what_the_agent_is_doing(self) -> None:
        self.assertEqual(text.describe_tool({"name": "Read", "input": {"file_path": "/a/b/notes.md"}}), "reading notes.md")
        self.assertEqual(text.describe_tool({"name": "Bash", "input": {"command": "ls -l"}}), "running: ls -l")
        self.assertEqual(text.describe_tool({"name": "Grep", "input": {"pattern": "needle"}}), "searching for needle")
        self.assertEqual(text.describe_tool({"name": "Unknown"}), "thinking…")
        event = events.read({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Write",
                                                                           "input": {"file_path": "/x/out.txt"}}]}})
        self.assertIn("· writing out.txt", [e.text for e in event])

    def test_usage_limit_at_takes_the_last_try_again_time(self) -> None:
        self.assertEqual(text.usage_limit_at(""), "")
        self.assertEqual(text.usage_limit_at("all fine"), "")
        said = "You've hit your usage limit. Please try again at Dec 10th, 2026 10:40 AM."
        self.assertEqual(text.usage_limit_at("noise\n" + said), textrules.usage_limit_at(said))
        self.assertEqual(text.usage_limit_at(said), "Dec 10th, 2026 10:40 AM")

    def test_git_options_switch_off_what_runs_a_program(self) -> None:
        self.assertIn("--no-optional-locks", git.GIT_SAFE)
        self.assertIn("core.fsmonitor=false", git.GIT_SAFE)
        self.assertIn("core.hooksPath=NUL" if os.name == "nt" else "core.hooksPath=/dev/null", git.GIT_SAFE)

    def test_codex_set_title_kills_stuck_child_tree_without_using_runs_or_windows_jobs(self) -> None:
        codex_tree = ast.parse((HERE / "board" / "engines" / "codex.py").read_text(encoding="utf-8"))
        imported_names = {
            a.name
            for n in ast.walk(codex_tree)
            if isinstance(n, ast.ImportFrom) and (n.module or "").endswith("runs")
            for a in n.names
        }
        self.assertNotIn("kill_tree", imported_names)
        with tempfile.TemporaryDirectory(prefix="board-codex-title-test-") as td:
            root = pathlib.Path(td)
            pids_file = root / "pids.json"
            script = root / "fake_codex.py"
            script.write_text(
                "import json, os, pathlib, subprocess, sys, time\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"pathlib.Path({str(pids_file)!r}).write_text(json.dumps({{'server': os.getpid(), 'child': child.pid}}), encoding='utf-8')\n"
                "for line in sys.stdin:\n"
                "    pkt = json.loads(line)\n"
                "    if 'id' in pkt:\n"
                "        print(json.dumps({'id': pkt['id'], 'result': {}}), flush=True)\n"
                "        if pkt.get('method') == 'thread/name/set':\n"
                "            break\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            exe = stand_in.make_python_cli(root / "bin", script, name="codex")
            with mock.patch.object(agents, "find_codex", return_value=exe):
                self.assertTrue(codex.Codex.set_title("sid-1", "Renamed thread"))
            pids = json.loads(pids_file.read_text(encoding="utf-8"))
            self.assertNotIn(pids["server"], peers._job_roots.values())
            self.assertNotIn(pids["child"], peers._job_roots.values())
            with mock.patch.object(sys, "platform", "win32"):
                self.assertFalse(peers.terminate_job(pids["server"]))
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and (runs.pid_alive(pids["server"]) or runs.pid_alive(pids["child"])):
                time.sleep(0.05)
            self.assertFalse(runs.pid_alive(pids["server"]))
            self.assertFalse(runs.pid_alive(pids["child"]))

    def test_kill_child_tree_matches_runs_kill_tree_on_windows_without_job(self) -> None:
        proc = mock.Mock(pid=4444)
        proc.poll.return_value = None
        proc.kill.side_effect = ProcessLookupError
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("taskkill", 15)) as run:
            self.assertFalse(peers.terminate_job(proc.pid))
            base.kill_child_tree(proc)
            run.assert_called_once_with(
                ["taskkill", "/PID", "4444", "/T", "/F"],
                capture_output=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            proc.kill.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()

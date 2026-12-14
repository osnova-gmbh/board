"""The command check runs from a copy of a few of the board's files (agents.RUNTIME_FILES), outside the package, with
`python -I -S`. Every file the check loads must be in that copy: on 13-14 Dec the merge check loaded board/ghcalls.py
from next to the copy's policy.py, the copy did not hold it, and every `gh pr merge` of a Codex run failed with an
ImportError (the run could not merge). A module that is missing must make the check ask, and say which one."""
import ast
import atexit
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from typing import Any

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-hook-imports-test-")).resolve()
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config
import pi_gate
import policy_hook

assert config.DATA == TMP, "tests must never touch the real data folder"

SHA = "a" * 40
MERGE = f"gh pr merge 12 -R osnova-gmbh/board --admin --merge --match-head-commit {SHA}"
LOAD_GHCALLS = r"""
import importlib.util, pathlib, sys
root = pathlib.Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("board_policy", root / "board" / "policy.py")
mod = importlib.util.module_from_spec(spec)
sys.modules["board_policy"] = mod
spec.loader.exec_module(mod)
mod.GHCALLS_SHA = sys.argv[2]
print(mod._ghcalls().__name__)
"""

CODEX_PROBE = r"""
import importlib.util, json, pathlib, sys
from types import ModuleType, SimpleNamespace
from typing import Any
root = pathlib.Path(sys.argv[1])
spec = importlib.util.spec_from_file_location('test_gate', root / 'pi_gate.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
real_load = gate.load

def github(args: list[str], cwd: str | None, timeout: float) -> tuple[int, str, str]:
    if args[:2] == ['pr', 'view']:
        return 0, json.dumps({'state': 'OPEN', 'headRefOid': 'a' * 40, 'baseRefName': 'main',
                              'mergeable': 'MERGEABLE', 'mergeStateStatus': 'CLEAN',
                              'statusCheckRollup': [{'name': 'checks', 'conclusion': 'SUCCESS'}]}), ''
    if args == ['api', 'repos/osnova-gmbh/board/compare/main...' + 'a' * 40]:
        return 0, json.dumps({'behind_by': 0}), ''
    raise AssertionError(args)

def deny(question: dict[str, Any]) -> dict[str, str]:
    return {'behavior': 'deny', 'message': question['input'].get('description') or 'unexpected question'}

def load(name: str, expected: str) -> ModuleType | SimpleNamespace:
    if name == 'perm_mcp.py':
        return SimpleNamespace(ask=deny)
    hook = real_load(name, expected)
    original = hook.load_policy
    def load_policy(source: bytes | None = None) -> ModuleType:
        policy = original(source)
        policy._ghcalls().RUNNER = github  # fixture transport only; real imports, hashes and merge checks
        return policy
    hook.load_policy = load_policy
    return hook

gate.load = load
sys.argv = ['pi_gate.py', '--codex']
gate.main()
"""


def board_files_used(source: str) -> set[str]:
    """The board modules a file imports, as paths under board/ ("from . import x", "from board import x", "board.x")."""
    out: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and (node.level or node.module == "board"):
            out.update(f"board/{a.name}.py" for a in node.names if not node.module or node.module == "board")
            if node.level and node.module:
                out.add(f"board/{node.module.split('.')[0]}.py")
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("board."):
            out.add(f"board/{node.module.split('.')[1]}.py")
        elif isinstance(node, ast.Import):
            out.update(f"board/{a.name.split('.')[1]}.py" for a in node.names if a.name.startswith("board."))
    return out


class RuntimeCopyHoldsWhatItLoads(unittest.TestCase):
    def test_every_board_file_the_check_imports_is_in_the_copy(self) -> None:
        for name in agents.RUNTIME_FILES:
            if name.endswith(".py"):
                missing = board_files_used(agents.runtime_source(name).read_text(encoding="utf-8")) - set(agents.RUNTIME_FILES)
                self.assertEqual(missing, set(), f"{name} imports board files that its runtime copy does not hold")

    def test_the_policy_file_loaded_by_its_path_from_the_copy_finds_ghcalls(self) -> None:
        folder, _ = agents.runtime()
        self.assertTrue((folder / "board" / "ghcalls.py").is_file())
        out = subprocess.run([sys.executable, "-I", "-S", "-c", LOAD_GHCALLS, str(folder), agents.runtime_sha("board/ghcalls.py")],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual((out.returncode, out.stdout.strip()), (0, "board_ghcalls"), out.stderr)

    def test_every_engine_receives_the_captured_helper_hash(self) -> None:
        expected = agents.runtime_sha("board/ghcalls.py")
        rules = json.loads(agents.pi_gate("T1", "r1")["BOARD_PI_GATE"])["rules"]
        self.assertEqual(rules["sha"]["board/ghcalls.py"], expected)
        settings = json.loads(agents.claude_settings())
        for item in settings["hooks"]["PreToolUse"]:
            args = item["hooks"][0]["args"]
            self.assertEqual(args[args.index("--expect-ghcalls") + 1], expected)


class CodexHelperIntegrity(unittest.TestCase):
    def run_codex(self, *, tamper: bool = False, expected: str | None = None) -> tuple[subprocess.CompletedProcess[str], pathlib.Path]:
        folder, _ = agents.runtime()
        rules = json.loads(agents.pi_gate("T1", "r1")["BOARD_PI_GATE"])["rules"]
        copied = pathlib.Path(tempfile.mkdtemp(prefix="codex-copy-", dir=TMP))
        shutil.copytree(folder, copied, dirs_exist_ok=True)
        home = copied / "home"
        home.mkdir()
        (home / "policy.json").write_text(json.dumps({"repo_rules": [{"id": "t", "repo": "osnova-gmbh/board",
                                                                       "allow": ["admin-merge"], "note": "test"}]}), encoding="utf-8")
        marker = copied / "tampered-code-ran"
        if tamper:
            (copied / "board" / "ghcalls.py").write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n",
                                                        encoding="utf-8")
        if expected is not None:
            rules["sha"]["board/ghcalls.py"] = expected
        rules.update(home=str(home), data=str(copied / "data"), port=0)
        env = {k: v for k, v in os.environ.items() if k not in ("BOARD_POLICY", "BOARD_THREAD", "BOARD_RUN", "GH_HOST", "GH_REPO")}
        env["BOARD_PI_GATE"] = json.dumps({"rules": rules})
        event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": MERGE}, "cwd": str(HERE)}
        out = subprocess.run([sys.executable, "-I", "-S", "-c", CODEX_PROBE, str(copied)], input=json.dumps(event),
                             capture_output=True, text=True, env=env, cwd=HERE, timeout=30)
        self.assertEqual((out.returncode, out.stderr), (0, ""), out.stdout)
        return out, marker

    def test_codex_allows_the_unchanged_copy_with_green_checks(self) -> None:
        out, marker = self.run_codex()
        self.assertEqual(out.stdout, "", "Codex reads an empty answer as allow")
        self.assertFalse(marker.exists())

    def test_codex_never_executes_a_tampered_helper(self) -> None:
        out, marker = self.run_codex(tamper=True)
        self.assertFalse(marker.exists(), "the helper's bytes must be checked before any of its code runs")
        answer = json.loads(out.stdout)["hookSpecificOutput"]
        self.assertEqual(answer["permissionDecision"], "deny")
        self.assertIn("PermissionError", answer["permissionDecisionReason"])

    def test_codex_requires_the_captured_helper_hash(self) -> None:
        for expected in ("", "0" * 64):
            with self.subTest(expected=expected):
                out, _ = self.run_codex(expected=expected)
                self.assertEqual(json.loads(out.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")


class MissingModuleAsks(unittest.TestCase):
    def broken_copy(self) -> pathlib.Path:
        folder, _ = agents.runtime()
        broken = pathlib.Path(tempfile.mkdtemp(prefix="copy-", dir=TMP))
        shutil.copytree(folder, broken, dirs_exist_ok=True)
        (broken / "board" / "ghcalls.py").unlink()
        return broken

    def test_the_hook_asks_and_names_the_missing_file(self) -> None:
        broken = self.broken_copy()
        home = pathlib.Path(tempfile.mkdtemp(prefix="home-", dir=TMP))      # the user's rule: agents merge in this repository
        (home / "policy.json").write_text(json.dumps({"repo_rules": [{"id": "t", "repo": "osnova-gmbh/board",
                                                                       "allow": ["admin-merge"], "note": "test"}]}), encoding="utf-8")
        repo = pathlib.Path(tempfile.mkdtemp(prefix="repo-", dir=TMP))
        for args in (["init", "-q"], ["remote", "add", "origin", "https://github.com/osnova-gmbh/board"]):
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
        event = {"hook_event_name": "PreToolUse", "tool_name": "PowerShell", "tool_input": {"command": MERGE}, "cwd": str(repo)}
        out = subprocess.run([sys.executable, "-I", "-S", str(broken / "policy_hook.py"), "--board-home", str(home)],
                             input=json.dumps(event), capture_output=True, text=True, env={**{k: v for k, v in os.environ.items() if k != "BOARD_POLICY"}, "BOARD_DATA": str(TMP)})
        answer = json.loads(out.stdout)["hookSpecificOutput"]
        self.assertEqual(answer["permissionDecision"], "ask")
        self.assertIn("board/ghcalls.py is missing", answer["permissionDecisionReason"])
        self.assertIn("ImportError", answer["permissionDecisionReason"])

    def test_describe_names_a_missing_module_and_never_more_than_the_error(self) -> None:
        for describe in (policy_hook.describe, pi_gate.describe):
            self.assertEqual(describe(ImportError("no module named x")), "ImportError: no module named x")
            self.assertEqual(describe(ValueError("secret in the message")), "ValueError")

    def test_codex_gate_asks_the_board_when_the_command_check_fails(self) -> None:
        asked: list[dict[str, Any]] = []

        class Hook:
            def read_args(self, argv: list[str]) -> str: return ""
            def log_error(self, e: BaseException) -> None: pass
            def decide(self, event: dict[str, Any], expect: str) -> None: raise ImportError("board/ghcalls.py is missing next to policy.py")

        class Bridge:
            def ask(self, question: dict[str, Any]) -> dict[str, str]:
                asked.append(question)
                return {"behavior": "allow"}
        old = pi_gate.load
        def load_for_test(name: str, sha: str) -> Hook | Bridge:
            return Hook() if name == "policy_hook.py" else Bridge()
        pi_gate.load = load_for_test
        self.addCleanup(setattr, pi_gate, "load", old)
        rules = {"sha": {"policy_hook.py": "x", "perm_mcp.py": "y"}, "home": str(HERE), "port": 1, "data": str(TMP),
                 "expect": "z", "thread": "T1", "run": "r1"}
        call = pi_gate.codex_call({"tool_name": "Bash", "tool_input": {"command": MERGE}, "cwd": str(TMP)})
        self.assertEqual(pi_gate.gate(call, rules), {"block": False})
        self.assertEqual(len(asked), 1, "the failed check goes to the board as a question, not to a refusal")
        self.assertIn("board/ghcalls.py is missing", asked[0]["input"]["description"])
        self.assertEqual(asked[0]["input"]["command"], MERGE)


if __name__ == "__main__":
    unittest.main()

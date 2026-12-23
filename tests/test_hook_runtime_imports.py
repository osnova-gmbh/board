"""The command check runs from a copy of a few of the board's files (agents.RUNTIME_FILES), outside the package, with
`python -I -S`. Every file the check loads must be in that copy: on 13-14 Dec the merge check loaded board/ghcalls.py
from next to the copy's policy.py, the copy did not hold it, and every `gh pr merge` of a Codex run failed with an
ImportError (the run could not merge). A module that is missing must make the check ask, and say which one."""
import ast
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-hook-imports-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config
from board.gates import pi_gate
from board.gates import policy_hook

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
import hashlib
mod.GHCALLS_SHA = hashlib.sha256((root / "board" / "ghcalls.py").read_bytes()).hexdigest()
print(mod._ghcalls().__name__)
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
    def test_every_board_file_the_check_imports_is_in_the_copy(self):
        for name in agents.RUNTIME_FILES:
            if name.endswith(".py"):
                missing = board_files_used((HERE / name).read_text(encoding="utf-8")) - set(agents.RUNTIME_FILES)
                self.assertEqual(missing, set(), f"{name} imports board files that its runtime copy does not hold")

    def test_the_policy_file_loaded_by_its_path_from_the_copy_finds_ghcalls(self):
        folder, _ = agents.runtime()
        self.assertTrue((folder / "board" / "ghcalls.py").is_file())
        out = subprocess.run([sys.executable, "-I", "-S", "-c", LOAD_GHCALLS, str(folder)], capture_output=True, text=True)
        self.assertEqual((out.returncode, out.stdout.strip()), (0, "board_ghcalls"), out.stderr)

    def test_the_copy_finds_the_provider_cli_in_the_adapter_it_holds(self):
        from board import policy
        folder, _ = agents.runtime()
        code = ("import importlib.util, sys; spec = importlib.util.spec_from_file_location('p', sys.argv[1]); "
                "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); print(m.PROVIDER_CLI)")
        env = {k: v for k, v in os.environ.items() if k != "BOARD_VPS_CLI"}
        out = subprocess.run([sys.executable, "-I", "-S", "-c", code, str(folder / "board" / "policy.py")],
                             capture_output=True, text=True, env=env)
        self.assertEqual((out.returncode, out.stdout.strip()), (0, policy.PROVIDER_CLI), out.stderr)
        broken = pathlib.Path(tempfile.mkdtemp(prefix="copy-", dir=TMP))
        shutil.copytree(folder, broken, dirs_exist_ok=True)
        shutil.rmtree(broken / "deploy")
        out = subprocess.run([sys.executable, "-I", "-S", "-c", code, str(broken / "board" / "policy.py")],
                             capture_output=True, text=True, env=env)
        self.assertNotEqual(out.returncode, 0)      # without the adapter the policy does not load: the check asks


class MissingModuleAsks(unittest.TestCase):
    def broken_copy(self) -> pathlib.Path:
        folder, _ = agents.runtime()
        broken = pathlib.Path(tempfile.mkdtemp(prefix="copy-", dir=TMP))
        shutil.copytree(folder, broken, dirs_exist_ok=True)
        (broken / "board" / "ghcalls.py").unlink()
        return broken

    def test_the_hook_asks_and_names_the_missing_file(self):
        broken = self.broken_copy()
        home = pathlib.Path(tempfile.mkdtemp(prefix="home-", dir=TMP))      # the user's rule: agents merge in this repository
        (home / "policy.json").write_text(json.dumps({"repo_rules": [{"id": "t", "repo": "osnova-gmbh/board",
                                                                       "allow": ["admin-merge"], "note": "test"}]}), encoding="utf-8")
        repo = pathlib.Path(tempfile.mkdtemp(prefix="repo-", dir=TMP))
        for args in (["init", "-q"], ["remote", "add", "origin", "https://github.com/osnova-gmbh/board"]):
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
        event = {"hook_event_name": "PreToolUse", "tool_name": "PowerShell", "tool_input": {"command": MERGE}, "cwd": str(repo)}
        out = subprocess.run([sys.executable, "-I", "-S", str(broken / "board" / "gates" / "policy_hook.py"), "--board-home", str(home)],
                             input=json.dumps(event), capture_output=True, text=True, env={**{k: v for k, v in os.environ.items() if k != "BOARD_POLICY"}, "BOARD_DATA": str(TMP)})
        answer = json.loads(out.stdout)["hookSpecificOutput"]
        self.assertEqual(answer["permissionDecision"], "ask")
        self.assertIn("board/ghcalls.py is missing", answer["permissionDecisionReason"])
        self.assertIn("ImportError", answer["permissionDecisionReason"])

    def test_describe_names_a_missing_module_and_never_more_than_the_error(self):
        for describe in (policy_hook.describe, pi_gate.describe):
            self.assertEqual(describe(ImportError("no module named x")), "ImportError")
            self.assertEqual(describe(ValueError("secret in the message")), "ValueError")

    def test_codex_gate_asks_the_board_when_the_command_check_fails(self):
        asked: list = []

        class Hook:
            def read_args(self, argv): pass
            def log_error(self, e): pass
            def decide(self, event, expect): raise ImportError("board/ghcalls.py is missing next to policy.py")

        class Bridge:
            def ask(self, question):
                asked.append(question)
                return {"behavior": "allow"}
        old = pi_gate.load
        pi_gate.load = lambda name, sha: Hook() if name == "board/gates/policy_hook.py" else Bridge()
        self.addCleanup(setattr, pi_gate, "load", old)
        rules = {"sha": {"board/gates/policy_hook.py": "x", "board/gates/perm_mcp.py": "y"}, "home": str(HERE), "port": 1, "data": str(TMP),
                 "expect": "z", "thread": "T1", "run": "r1"}
        call = pi_gate.codex_call({"tool_name": "Bash", "tool_input": {"command": MERGE}, "cwd": str(TMP)})
        self.assertEqual(pi_gate.gate(call, rules), {"block": False})
        self.assertEqual(len(asked), 1, "the failed check goes to the board as a question, not to a refusal")
        self.assertIn("board/ghcalls.py is missing", asked[0]["input"]["description"])
        self.assertEqual(asked[0]["input"]["command"], MERGE)


if __name__ == "__main__":
    unittest.main()

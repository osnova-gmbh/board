"""Regression tests for read-only `git config` hook queries versus mutating/bypass forms.

Exercises both the classifier (`board/policy.py`) and the real gate boundary (`policy_hook.py` subprocess and
`pi_gate.py` runtime check), plus real disposable Git repository read trials verifying supported getters leave
`.git/config` and hook state unchanged. No safety-check bypass commands are ever executed.
"""
from __future__ import annotations

import atexit
import concurrent.futures
import hashlib
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from board.gates import pi_gate
from board import agents, config, policy

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-git-config-hooks-test-"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
HOOK = ROOT / "board" / "gates" / "policy_hook.py"

READ_ONLY_GETTERS = [
    "git config core.hooksPath",
    "git config --local core.hooksPath",
    "git config --global core.hooksPath",
    "git config --system core.hooksPath",
    "git config --worktree core.hooksPath",
    "git config --show-origin core.hooksPath",
    "git config --show-scope core.hooksPath",
    "git config --show-origin --show-scope core.hooksPath",
    "git config --path core.hooksPath",
    "git config --includes core.hooksPath",
    "git config -- core.hooksPath",
    "git config --get core.hooksPath",
    "git config --show-origin --get core.hooksPath",
    "git config --get --show-origin core.hooksPath",
    "git config --local --get core.hooksPath",
    "git config --local --show-origin --get core.hooksPath",
    "git config --show-origin --show-scope --get core.hooksPath",
    "git config --get-all core.hooksPath",
    r"git config --get-regexp '^core\.hooksPath$'",
    r"git config --get core.hooksPath '^\.githooks$'",
    "git config --null --get core.hooksPath",
    "git config -z --get core.hooksPath",
    'git config --default "" --get core.hooksPath',
    "git config get core.hooksPath",
    "git config get --show-origin core.hooksPath",
    "git config get --local --show-origin --show-scope core.hooksPath",
    "git config get --all core.hooksPath",
    r"git config get --regexp '^core\.hooksPath$'",
    r"git config get --value='\.githooks' core.hooksPath",
    "git -C repo config core.hooksPath",
    "git -C repo config --show-origin --get core.hooksPath",
    "git --no-pager config --show-origin --get core.hooksPath",
    "git config core.hooksPath 2>&1",
    "git config --show-origin --get core.hooksPath 2>/dev/null",
    "git config --show-origin --get core.hooksPath 2>$null",
    "git config core.hooksPath || true",
    "git config --show-origin --get core.hooksPath || echo unset",
    "cd repo && git config core.hooksPath",
    "cd repo && git config --show-origin --get core.hooksPath",
    "cd repo && git status && git config --show-origin --get core.hooksPath",
    "git config core.hooksPath && git config --show-origin --get core.hooksPath",
    "bash -c 'git config --show-origin --get core.hooksPath'",
    'bash -c "cd repo && git config --show-origin --get core.hooksPath"',
    'pwsh -NoProfile -Command "cd repo; git config --show-origin --get core.hooksPath"',
    "Set-Location repo; git config --show-origin --get core.hooksPath",
]

ADVERSARIAL_SKIP_CHECKS = [
    "git config core.hooksPath*",
    "git config core.hooksPath?",
    "git config core.hooksPath[ab]",
    "git config core.hooksPath{a,b}",
    # Shell expansion can turn one apparent key into a key/value write.
    "git config core.hooksPath$0",
    "git config core.hooksPath$1",
    "git config core.hooksPath$9",
    "git config core.hooksPath${1}",
    "git config core.hooksPath$$",
    "git config core.hooksPath$-",
    "git config core.hooksPath @values",
    "bash -c 'git config $1 $2' _ core.hooksPath /dev/null",
    "bash -c 'git config core.hooksPath' _ /dev/null",
    'git --config-env="core.hooksPath=EVIL" commit -m x',
    'git -c core."hooksPath"=/dev/null commit -m x',
    # Direct setters (implicit and explicit)
    "git config core.hooksPath /dev/null",
    "git config core.hooksPath .githooks",
    'git config core.hooksPath ""',
    "git config core.hooksPath ''",
    'git config core.hooksPath " "',
    "git config --local core.hooksPath /dev/null",
    "git config --global core.hooksPath /dev/null",
    "git config --worktree core.hooksPath /dev/null",
    "git config --show-origin core.hooksPath /dev/null",
    "git config --file .git/config core.hooksPath /dev/null",
    "git -C repo config core.hooksPath /dev/null",
    "git --git-dir=.git config core.hooksPath /dev/null",
    # Options after key name (Git treats trailing tokens as the value to write)
    "git config core.hooksPath --show-origin",
    "git config core.hooksPath --get",
    "git config -- core.hooksPath /dev/null",
    "git config -- core.hooksPath --show-origin",
    # Unsets, removals, additions, replacements, edits, modern mutators
    "git config --unset core.hooksPath",
    "git config --unset-all core.hooksPath",
    "git config --add core.hooksPath /dev/null",
    "git config --replace-all core.hooksPath /dev/null",
    "git config set core.hooksPath /dev/null",
    "git config unset core.hooksPath",
    "git config unset --all core.hooksPath",
    "git config -e core.hooksPath",
    "git config --edit core.hooksPath",
    # Conflicting, ambiguous, dynamic, and obfuscated forms
    "git config --get --unset core.hooksPath",
    "git config --show-origin --get --add core.hooksPath /dev/null",
    "git config --get core.hooksPath --unset",
    "git config --get core.hooksPath a b",
    "git config get core.hooksPath /dev/null",
    "git config --unknown core.hooksPath",
    "git config --comment x core.hooksPath",
    "git config --get=core.hooksPath",
    "git config core.hooksPath $(echo /dev/null)",
    "git config core.hooksPath `echo /dev/null`",
    "git config core.hooksPath $VAL",
    'git config core.hooksPath ">/dev/null"',
    "git config core.hooksPath >/dev/null /dev/null",
    'git config core.hooksPath "',
    'git config core.hooksPath"',
    "git config core.'hooksPath' /dev/null",
    r"git config core\.hooksPath /dev/null",
    'g"i"t config core.hooksPath /dev/null',
    "echo /dev/null | xargs git config core.hooksPath",
    'bash -c "git config core.hooksPath /dev/null"',
    'bash -c "git config core.hooksPath',
    "python -c \"import subprocess; subprocess.run(['git', 'config', 'core.hooksPath', '/dev/null'])\"",
    # Compound commands pairing a safe getter with a write or safety-check bypass suffix
    "git config core.hooksPath && git config core.hooksPath /dev/null",
    "git config --show-origin --get core.hooksPath && git config --unset core.hooksPath",
    "git config --show-origin --get core.hooksPath; git commit --no-verify -m x",
    "git config core.hooksPath || git commit -n -m x",
    "git config core.hooksPath && HUSKY=0 git commit -m x",
    "git config core.hooksPath && SKIP=lint git commit -m x",
    "git config core.hooksPath && LEFTHOOK=0 git push origin feature/x",
    "git config core.hooksPath && git -c core.hooksPath=/dev/null commit -m x",
    "git config core.hooksPath && gh pr merge 12 --admin",
    "git config core.hooksPath && gh workflow disable ci.yml",
    "git config core.hooksPath && gh api repos/o/r/branches/main/protection -X DELETE",
    # Preserved standalone skip-checks controls
    "git -c core.hooksPath=/dev/null config --get core.hooksPath",
    "git -c core.hooksPath=/dev/null commit -m x",
    "git --config-env=core.hooksPath=EVIL commit -m x",
    "git --config-env=core.hooksPath=EVIL config --get core.hooksPath",
    "HUSKY=0 git commit -m x",
    "HUSKY_SKIP_HOOKS=1 git commit -m x",
    "SKIP=mypy git commit -m x",
    "LEFTHOOK=0 git push origin feature/x",
    "git commit --no-verify -m x",
    "git commit -n -m x",
    "gh pr merge 12 --admin",
    "gh workflow disable ci.yml",
    "gh api repos/o/r/branches/main/protection -X DELETE",
]


def _run_hook(command: str, policy_path: str, data_dir: pathlib.Path, tool: str = "Bash") -> str:
    event = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": {"command": command},
        "cwd": str(data_dir),
    }
    env = {**os.environ, "BOARD_POLICY": policy_path, "BOARD_DATA": str(data_dir)}
    done = subprocess.run(
        [sys.executable, "-I", str(HOOK)],
        input=json.dumps(event).encode("utf-8"),
        capture_output=True,
        env=env,
        cwd=str(data_dir),
        timeout=120,
        check=False,
    )
    if done.returncode != 0:
        raise AssertionError(f"hook exited {done.returncode} for {command!r}: {done.stderr.decode('utf-8', 'replace')}")
    out = done.stdout.decode("utf-8").strip()
    if not out:
        return ""
    parsed = json.loads(out)
    return str(parsed["hookSpecificOutput"]["permissionDecision"])


class GitConfigHooksPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="case-", dir=TMP))
        self.policy_path = self.tmp / "policy.json"
        self.policy_path.write_text(json.dumps({"preset": "balanced"}), encoding="utf-8")
        self._prev_forced = policy.FORCED
        policy.FORCED = {"preset": "balanced"}

    def tearDown(self) -> None:
        policy.FORCED = self._prev_forced
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_read_only_hook_config_getters_are_not_skip_checks_and_pass_hook_gate(self) -> None:
        for cmd in READ_ONLY_GETTERS:
            with self.subTest(classifier=cmd):
                hits = policy.classify_command(cmd, str(self.tmp))
                self.assertNotIn("skip-checks", [h.cls for h in hits], cmd)
                verdict = policy.command_verdict(cmd, str(self.tmp))
                self.assertEqual(verdict.action, "none", cmd)
                self.assertNotIn("skip-checks", verdict.classes, cmd)

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            decisions = list(pool.map(lambda c: _run_hook(c, str(self.policy_path), self.tmp), READ_ONLY_GETTERS))
        for cmd, decision in zip(READ_ONLY_GETTERS, decisions, strict=True):
            with self.subTest(hook=cmd):
                self.assertEqual(decision, "", cmd)

        # PowerShell tool invocations for the key getter forms pass cleanly too.
        ps_cases = [
            "git config core.hooksPath",
            "git config --show-origin --get core.hooksPath",
            'pwsh -NoProfile -Command "cd repo; git config --show-origin --get core.hooksPath"',
        ]
        for cmd in ps_cases:
            with self.subTest(powershell=cmd):
                self.assertEqual(_run_hook(cmd, str(self.policy_path), self.tmp, tool="PowerShell"), "", cmd)

    def test_shell_expanded_config_arguments_do_not_pass_as_readonly_glue(self) -> None:
        commands = [
            "git config core.hooks*", "git config core.hooks?ath",
            "git config core.hooks[Pp]ath", "git config core.hooks{Path,Path}",
            "git config @values",
        ]
        for command in commands:
            with self.subTest(command=command):
                self.assertFalse(policy._git_config_readonly(command))
                self.assertEqual(_run_hook(command, str(self.policy_path), self.tmp), "ask")

    def test_file_scoped_read_is_not_skip_checks_but_still_asks_at_hook_gate(self) -> None:
        cmd = "git config --file .git/config --get core.hooksPath"
        verdict = policy.command_verdict(cmd, str(self.tmp))
        self.assertEqual(verdict.action, "none")
        self.assertNotIn("skip-checks", verdict.classes)
        # Arbitrary -f/--file reads are not treated as silent glue at the hook boundary.
        self.assertEqual(_run_hook(cmd, str(self.policy_path), self.tmp), "ask")

    def test_non_hooks_config_mutations_still_ask_at_hook_gate(self) -> None:
        for cmd in ("git config user.name evil", "git config edit", "git config --get --unset user.name"):
            with self.subTest(command=cmd):
                self.assertEqual(_run_hook(cmd, str(self.policy_path), self.tmp), "ask", cmd)

    def test_adversarial_writes_and_bypass_suffixes_stay_skip_checks_across_classifier_and_hook(self) -> None:
        for cmd in ADVERSARIAL_SKIP_CHECKS:
            with self.subTest(classifier=cmd):
                hits = policy.classify_command(cmd, str(self.tmp))
                self.assertIn("skip-checks", [h.cls for h in hits], cmd)
                verdict = policy.command_verdict(cmd, str(self.tmp))
                self.assertEqual(verdict.action, "user", cmd)
                self.assertIn("skip-checks", verdict.classes, cmd)

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            decisions = list(pool.map(lambda c: _run_hook(c, str(self.policy_path), self.tmp), ADVERSARIAL_SKIP_CHECKS))
        for cmd, decision in zip(ADVERSARIAL_SKIP_CHECKS, decisions, strict=True):
            with self.subTest(hook=cmd):
                self.assertEqual(decision, "ask", cmd)

    def test_pi_gate_allows_readonly_getters_and_blocks_mutators_without_executing_them(self) -> None:
        # Build a real isolated runtime copy with sha256 verification and a stub bridge that records calls.
        runtime = self.tmp / "runtime"
        (runtime / "board" / "gates").mkdir(parents=True)
        (runtime / "deploy" / "vps").mkdir(parents=True)
        for rel in ("board/gates/policy_hook.py", "board/policy.py", "board/ghcalls.py", *agents.ADAPTER_FILES):
            shutil.copy2(ROOT / rel, runtime / rel)
        bridge_log = self.tmp / "bridge-calls.jsonl"
        (runtime / "board" / "gates" / "perm_mcp.py").write_text(
            "import json, pathlib\n"
            f"LOG = pathlib.Path({str(bridge_log)!r})\n"
            "def ask(q):\n"
            "    with LOG.open('a', encoding='utf-8') as f:\n"
            "        f.write(json.dumps(q) + '\\n')\n"
            "    return {'behavior': 'deny', 'message': 'denied by test bridge'}\n",
            encoding="utf-8",
        )
        sha = {
            name: hashlib.sha256((runtime / name).read_bytes()).hexdigest()
            for name in ("board/gates/policy_hook.py", "board/gates/perm_mcp.py", "board/policy.py", "board/ghcalls.py")
        }
        rules = {
            "home": str(self.tmp),
            "port": 0,
            "data": str(self.tmp),
            "thread": "T-test",
            "run": "run-1",
            "expect": sha["board/policy.py"],
            "sha": {k: sha[k] for k in ("board/gates/policy_hook.py", "board/gates/perm_mcp.py", "board/ghcalls.py")},
            "deny_edit": [],
            "ask_edit": [],
            "ask_read": [],
            "never_touch": [],
        }
        # The gate registers runtime copies by name. Restore the worker's imports
        # before tearDown removes the files those modules read.
        names = ("policy_hook", "perm_mcp", "board_policy")
        previous = {name: sys.modules[name] for name in names if name in sys.modules}
        prev_here = pi_gate.HERE
        prev_env = os.environ.get("BOARD_POLICY")
        pi_gate.HERE = runtime
        os.environ["BOARD_POLICY"] = str(self.policy_path)
        try:
            for cmd in (
                "git config core.hooksPath",
                "git config --show-origin --get core.hooksPath",
                "cd repo && git config --show-origin --get core.hooksPath",
            ):
                res = pi_gate.gate({"tool": "bash", "input": {"command": cmd}, "cwd": str(self.tmp)}, rules)
                self.assertEqual(res, {"block": False}, cmd)
            self.assertFalse(bridge_log.exists(), "read-only getters should not escalate to the permission bridge")

            for cmd in (
                "git config core.hooksPath /dev/null",
                "git config --unset core.hooksPath",
                "git config core.hooksPath --show-origin",
                "git config --show-origin --get core.hooksPath && git config core.hooksPath /dev/null",
            ):
                res = pi_gate.gate({"tool": "bash", "input": {"command": cmd}, "cwd": str(self.tmp)}, rules)
                self.assertTrue(res.get("block"), cmd)
            recorded = [json.loads(line) for line in bridge_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(recorded), 4)
        finally:
            pi_gate.HERE = prev_here
            for name in names:
                sys.modules.pop(name, None)
            sys.modules.update(previous)
            if prev_env is None:
                os.environ.pop("BOARD_POLICY", None)
            else:
                os.environ["BOARD_POLICY"] = prev_env

    def test_disposable_git_repo_read_trials_leave_config_and_hooks_unchanged(self) -> None:
        repo = self.tmp / "disposable-repo"
        repo.mkdir()
        subprocess.run(["git", *config.GIT_SAFE, "init", "-q"], cwd=repo, check=True)
        hooks_dir = repo / ".githooks"
        hooks_dir.mkdir()
        hook_file = hooks_dir / "pre-commit"
        hook_body = "#!/usr/bin/env sh\nexit 0\n"
        hook_file.write_text(hook_body, encoding="utf-8")
        hook_file.chmod(hook_file.stat().st_mode | stat.S_IXUSR)
        subprocess.run(
            ["git", *config.GIT_SAFE, "config", "--local", "core.hooksPath", ".githooks"],
            cwd=repo,
            check=True,
        )

        git_config = repo / ".git" / "config"
        config_before = git_config.read_bytes()
        hook_bytes_before = hook_file.read_bytes()
        hook_mode_before = hook_file.stat().st_mode

        clean_env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        clean_env["GIT_CONFIG_NOSYSTEM"] = "1"
        clean_env["GIT_CONFIG_GLOBAL"] = str(self.tmp / "empty-gitconfig")
        (self.tmp / "empty-gitconfig").write_text("", encoding="utf-8")

        trials: list[tuple[list[str], str]] = [
            (["git", "config", "core.hooksPath"], ".githooks"),
            (["git", "config", "--local", "core.hooksPath"], ".githooks"),
            (["git", "config", "--get", "core.hooksPath"], ".githooks"),
            (["git", "config", "--show-origin", "--get", "core.hooksPath"], "file:.git/config\t.githooks"),
            (["git", "config", "--local", "--show-origin", "--show-scope", "--get", "core.hooksPath"],
             "local\tfile:.git/config\t.githooks"),
            (["git", "config", "--get-all", "core.hooksPath"], ".githooks"),
            (["git", "config", "--get-regexp", r"^core\.hooksPath$"], "core.hookspath .githooks"),
            (["git", "config", "--get", "core.hooksPath", r"^\.githooks$"], ".githooks"),
            (["git", "config", "--", "core.hooksPath"], ".githooks"),
            (["git", "-C", str(repo), "config", "--show-origin", "--get", "core.hooksPath"],
             "file:.git/config\t.githooks"),
        ]
        ver_out = subprocess.run(["git", "--version"], capture_output=True, text=True, check=True).stdout
        parts = [int(p) for p in ver_out.split() if p[0].isdigit() for p in p.split(".")[:2] if p.isdigit()]
        if len(parts) >= 2 and (parts[0], parts[1]) >= (2, 46):
            trials.extend([
                (["git", "config", "get", "core.hooksPath"], ".githooks"),
                (["git", "config", "get", "--show-origin", "core.hooksPath"], "file:.git/config\t.githooks"),
            ])

        for argv, expected in trials:
            with self.subTest(argv=argv):
                res = subprocess.run(argv, cwd=repo, env=clean_env, capture_output=True, text=True, check=False)
                self.assertEqual(res.returncode, 0, f"{argv}: stderr={res.stderr!r}")
                self.assertEqual(res.stdout.strip(), expected, argv)

        # Also verify value-free and --default getters on an unconfigured disposable repo leave config untouched.
        unset_repo = self.tmp / "unset-repo"
        unset_repo.mkdir()
        subprocess.run(["git", *config.GIT_SAFE, "init", "-q"], cwd=unset_repo, check=True)
        unset_cfg = unset_repo / ".git" / "config"
        unset_before = unset_cfg.read_bytes()
        r_unset = subprocess.run(["git", "config", "core.hooksPath"], cwd=unset_repo, env=clean_env, capture_output=True, text=True)
        self.assertEqual(r_unset.returncode, 1)
        self.assertEqual(r_unset.stdout, "")
        r_default = subprocess.run(
            ["git", "config", "--default", "", "--get", "core.hooksPath"],
            cwd=unset_repo,
            env=clean_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_default.returncode, 0)
        self.assertEqual(r_default.stdout.strip(), "")
        self.assertEqual(unset_cfg.read_bytes(), unset_before)

        # Verify the configured repo's `.git/config`, `core.hooksPath`, and hook files are completely unchanged.
        self.assertEqual(git_config.read_bytes(), config_before)
        self.assertEqual(hook_file.read_bytes(), hook_bytes_before)
        self.assertEqual(hook_file.stat().st_mode, hook_mode_before)
        self.assertEqual(sorted(p.name for p in hooks_dir.iterdir()), ["pre-commit"])


if __name__ == "__main__":
    unittest.main()

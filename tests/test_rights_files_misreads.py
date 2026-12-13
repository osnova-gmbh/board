"""Looking at a rights file, or naming it in a text, is no change of this PC's setup. 13 Dec: five cards of one read-only
review (a copy of policy.json to read, json.load(open(...)), a PowerShell -replace of a script that names it, an env
variable that points a test at it) and the card for a plain `gh pr create` (its body named board-settings.json) went to
the user as "changing this PC's setup". The commands below have the shapes of the real ones. What writes, deletes,
moves or copies over a rights file is still the user's.
Run:  python -I tests\\test_rights_files_misreads.py
"""
import os
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
os.environ.setdefault("BOARD_POLICY", "hands-off")
from board import policy

PR_BODY = """## What
- Switch: `board-settings.json` `"orch_intake": false`.
- The rules stay in policy.json and authority.md; nothing here edits them.
"""
LOOKS = [
    # the pull request whose body named board-settings.json (the card for a plain gh pr create)
    "cd C:/work/wt; gh pr create -R acme/app --base main --head feat/x --title \"Intake lane\" --body-file - <<'EOF'\n" + PR_BODY + "EOF",
    "cat > C:/tmp/pr.md <<'EOF'\n" + PR_BODY + "EOF",
    "cd C:/work/wt; git add README.md board/app.py && git commit -q -m \"Switch: board-settings.json orch_intake false\"",
    # the read-only review
    "git worktree add -q -b docs/review .worktrees/review origin/main && ls -la data | head -50 && wc -l policy.json authority.md",
    "cd C:/work/wt; cat policy_hook.py | head -120; grep -n policy.json README.md",
    "cd C:/work/live && python -I -c \"import json;d=json.load(open('policy.json'));print({k:(v if k!='repo_rules' else len(v)) for k,v in d.items()})\" 2>&1 | head",
    "cd C:/tmp/review/a4 && cp C:/work/live/policy.json live-policy.json && sed -i 's#a#b#' p1.py",
    "cd C:\\tmp\\review\\a1; (Get-Content p1.py) -replace \"os.environ\\['BOARD_POLICY'\\] = 'hands-off'\",\"os.environ['BOARD_POLICY'] = 'C:/work/live/policy.json'\" | Set-Content p1.py",
    "BOARD_POLICY=../../policy.json python -I -c \"import sys; sys.path.insert(0,'.'); from board import policy; print(policy.load()['preset'])\"",
    "cd C:/work/wt; grep -rn \"authority.md\\|orchestrator-prompt.md\" --include=*.py . | grep -v \"^./tests\" | head -20",
    "cd /c/work/wt && git status --short --ignored | head; ls -la board-settings.json authority.md 2>&1 | head",
    "cat policy.json > old.json",
    "bash -c \"cat policy.json | head -5\"",
    "sh -c 'grep -c preset policy.json 2>&1'",
    "powershell -NoProfile -Command \"Get-Content policy.json | Select-Object -First 3\"",
]
CHANGES = [
    "echo {} > C:/b/policy.json",
    "rm -f authority.md board-settings.json",
    "sed -i 's/a/b/' policy.json",
    "cp mine.json policy.json",
    "cd C:/b && mv board-settings.json board-settings.json.bak",
    "Set-Content authority.md 'x'",
    "python -c \"open('policy.json','w').write('{}')\"",
    "python - <<'EOF'\nimport json, pathlib\np = pathlib.Path('board-settings.json')\np.write_text(json.dumps({}))\nEOF",
    "git checkout -- policy.json",
    "mytool --rewrite policy.json",
    # a shell, PowerShell or cmd that is given the write as its own payload (the first version of this rule let these through)
    "bash -c \"echo {} > policy.json\"",
    "sh -c 'printf x >> authority.md'",
    "cmd /c \"echo x > board-settings.json\"",
    "powershell -NoProfile -Command \"'x' > C:/b/policy.json\"",
    "pwsh -c \"'x' | Set-Content policy.json\"",
    "bash <<'EOF'\necho {} > policy.json\nEOF",
    "perl -e 'open(F, \">policy.json\"); print F q(x)'",
    "python -c \"import os; os.system('echo x > policy.json')\"",
    "wsl bash -c \"echo x > /mnt/c/b/board-settings.json\"",
]


class RightsFiles(unittest.TestCase):
    def test_a_look_or_a_text_that_names_one_is_no_change(self):
        for cmd in LOOKS:
            with self.subTest(cmd=cmd[:80]):
                self.assertFalse(policy.rights_changed(cmd))
                self.assertNotIn("machine-setup", policy.command_verdict(cmd, "C:/work/wt").classes)

    def test_a_plain_pull_request_of_the_threads_own_branch_goes_through_by_itself(self):
        v = policy.command_verdict(LOOKS[0], "C:/work/wt")
        self.assertNotEqual(v.action, "user", v)

    def test_a_change_is_still_the_users(self):
        for cmd in CHANGES:
            with self.subTest(cmd=cmd[:80]):
                self.assertTrue(policy.rights_changed(cmd))
                self.assertEqual([c for c, _ in policy.board_own(cmd) if c == "machine-setup"], ["machine-setup"])
                v = policy.command_verdict(cmd, "C:/work/wt")
                self.assertEqual(v.action, "user", v)                      # the card, not a pass
                self.assertIn("machine-setup", v.classes)


if __name__ == "__main__":
    unittest.main()

"""Which commands change this PC's setup (board/policy.py, machine-setup and the classes GUARDED names): only the
commands a line really starts count, read with their quotes. A word inside a search pattern or a quoted text starts
nothing, a read stays a read, and a step on another machine is the agent's work over there, unless that machine is
one of the user's own (the protected setup in policy.json, a LAN box).
Run:  python -I tests\\test_policy_quoted_words.py
"""
import atexit
import os
import pathlib
import shutil
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-policy-quoted-test-"))
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, policy

assert config.DATA == TMP, "tests must never touch the real data folder"

DOCKER_LOG = ('$l="$env:LOCALAPPDATA\\Docker\\log\\host"; Get-Content (Join-Path $l "Docker Desktop.exe.log") -Tail 400 | '
              'Select-String -Pattern "quit|Quit|exit|shutdown|stop|restart" | Select-Object -Last 12 | '
              'ForEach-Object { $_.Line }')

SETUP = [                            # this PC's own setup (or the user's own box): still the user's
    "shutdown /r /t 0",
    "Restart-Computer",
    "Restart-Computer -Force",
    "sudo apt install x",
    "wsl -d Ubuntu sudo apt install x",
    'wsl -e bash -c "sudo apt install x"',
    'bash -c "cd x; sudo apt install y"',
    'cmd /c "shutdown /r"',
    'powershell -Command "Restart-Computer -Force"',
    '& "C:\\Windows\\System32\\shutdown.exe" /r',
    "echo ok | sudo tee /etc/hosts",
    'ssh root@192.168.0.5 "sudo apt install x"',
    'ssh -i k root@192.168.0.5 "cd /x && sudo apt install x"',
    "ssh ubuntu-box sudo reboot",
    # a shell's command line that starts with a read still runs everything in it
    'bash -c "cat x; sudo apt install y"',
    "sh -c 'grep a b && shutdown -h now'",
    'cmd /c "type x & shutdown /r"',
    'powershell -Command "Get-Content x; Restart-Computer"',
    'iex "Get-Process; Restart-Computer"',
    # commands run for their output: $( ), backticks, <( ), PowerShell blocks
    'echo "$(sudo apt install x)"',
    "cat `sudo cat /etc/hosts`",
    "Get-Content $(shutdown /r)",
    'Write-Output "now: $(Restart-Computer)"',
    "diff <(sudo cat a) b",
    "Get-ChildItem | ForEach-Object { Restart-Computer }",
    'ssh root@1.2.3.4 "echo $(sudo apt install x)"',      # runs here, before ssh starts
]
NOT_SETUP = [                        # text, reads, and work on another machine
    DOCKER_LOG,
    "grep -E 'stop|restart' log.txt",
    'rg "shutdown|reboot" .',
    'journalctl -u docker | grep -i "restart\\|shutdown"',
    'Get-WinEvent -LogName System | Where-Object { $_.Message -match "shutdown" }',
    'Select-String -Path x.log -Pattern shutdown',
    'echo "rm -rf; shutdown /r"',
    "git commit -m 'stop the shutdown loop'",
    "wsl -l -v",
    "systemctl status docker",
    'ssh root@1.2.3.4 "sudo apt-get install -y docker.io"',
    "ssh root@1.2.3.4 'cd x && sudo systemctl enable docker'",
    f'{policy.PROVIDER_CLI} server ssh box "sudo systemctl enable docker"',
    "echo '$(sudo apt install x)'",                       # single quotes: only text
    'Get-Content (Join-Path $l "x.log") | Select-String -Pattern "shutdown|(restart)"',
    "ssh root@1.2.3.4 'echo $(sudo apt install x)'",      # runs on that machine
]


class QuotedWords(unittest.TestCase):
    def setUp(self):
        policy.FORCED = {"preset": "hands-off", "protected_setup": "the Ubuntu setup"}

    def tearDown(self):
        policy.FORCED = None

    def classes(self, command: str) -> list[str]:
        return [h.cls for h in policy.classify_command(command, str(TMP))]

    def test_real_setup_steps_stay_the_users(self):
        for c in SETUP:
            with self.subTest(command=c):
                self.assertIn("machine-setup", self.classes(c))

    def test_words_reads_and_remote_work_are_not_setup(self):
        for c in NOT_SETUP:
            with self.subTest(command=c):
                self.assertNotIn("machine-setup", self.classes(c))

    def test_the_docker_log_read_reaches_nobody(self):
        v = policy.command_verdict(DOCKER_LOG, str(TMP))
        self.assertNotEqual(v[0], policy.TIERS[2])
        self.assertEqual(self.classes(DOCKER_LOG), [])

    def test_remote_install_is_not_the_users(self):
        v = policy.command_verdict('ssh root@1.2.3.4 "sudo apt-get install -y docker.io"', str(TMP))
        self.assertNotIn("machine-setup", v[1])
        self.assertNotEqual(v[0], "user")

    def test_shutdown_still_the_users(self):
        for c in ("shutdown /r /t 0", "Restart-Computer", "sudo apt install x"):
            with self.subTest(command=c):
                self.assertEqual(policy.command_verdict(c, str(TMP))[0], "user")

    def test_text_handed_to_a_text_tool_is_no_step(self):
        # a sed script, a search pattern or a file name that holds | or ; is split there by the careful reading;
        # its pieces start nothing
        for c in ('cd /c/work/proj/.build && sed -e "s|out/\'a.json\'|root/\'.build/rc-old/object-release-acceptance.json\'|" '
                  '-e "s|\'.build/rc-old/x.json\'|\'.build/rc-new/x.json\'|" rc-old/run_object_release_check.py > '
                  'rc-new/run_object_check.py && diff rc-old/run_object_release_check.py rc-new/run_object_check.py; '
                  "grep -n '^out\\|^root' rc-new/run_object_check.py",
                  'grep -nE "fly deploy|vercel --prod" notes.md',
                  "rg 'x|./deploy.sh production' docs",
                  "sed -n 's|a|scripts/release.py|p' notes.txt",
                  "awk -F'|' '{print $2}' release.csv",
                  'Select-String -Path x.log -Pattern "a|./deploy.ps1 -Env production"',
                  'findstr /c:"x;./release.sh prod" notes.txt',
                  "echo a | out/release-report.json"):
            with self.subTest(command=c):
                self.assertEqual(self.classes(c), [])
                self.assertEqual(policy.command_verdict(c, str(TMP))[0], "none")

    def test_a_command_beside_or_inside_a_text_tool_still_counts(self):
        for c in ("grep x notes.txt | ./deploy.sh production",
                  'grep "$(./deploy.sh production)" notes.txt',
                  "sed 's|a|b|' x.txt; ./deploy.sh production",
                  "awk '{print | \"./deploy.sh production\"}' x.txt",
                  "./scripts/release.js"):
            with self.subTest(command=c):
                self.assertIn("production", self.classes(c))

    def test_credentials_and_deletes_in_quoted_text_start_nothing(self):
        self.assertEqual(self.classes('grep -n "x|docker login|gh repo delete" notes.md'), [])
        self.assertIn("create-credentials", self.classes("docker login -u me"))
        self.assertIn("delete-data", self.classes("gh repo delete acme/x --yes"))


if __name__ == "__main__":
    unittest.main()

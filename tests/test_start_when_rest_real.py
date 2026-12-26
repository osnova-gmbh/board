"""Poll PR conditions through a real subprocess with only REST available."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class PullRequestWait(unittest.TestCase):
    def test_failed_status_blocks_green_wait_until_new_head_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli = root / "gh.py"
            cli.write_text("""
import json
import sys
from pathlib import Path

assert sys.argv[1:3] == ["api", "-i"]
path = sys.argv[3].split("?")[0]
sha = Path("head").read_text()
repo = "repos/example/project"
if path == f"{repo}/pulls/7":
    data = {"state": "open", "merged": False, "head": {"sha": sha}}
elif path == f"{repo}/commits/{sha}/check-runs":
    data = {"total_count": 1, "check_runs": [{"name": "lint", "status": "completed", "conclusion": "success"}]}
elif path == f"{repo}/commits/{sha}/status":
    state = "failure" if sha.startswith("a") else "success"
    data = {"state": state, "total_count": 1, "statuses": [{"context": "build", "state": state}]}
else:
    raise ValueError(path)
print("HTTP/2 200 OK")
print()
print(json.dumps(data))
""", encoding="utf-8")
            poll = """
import subprocess
import sys
from pathlib import Path
from board import ghcalls, startwhen

def run(args, cwd, timeout):
    result = subprocess.run([sys.executable, "gh.py", *args], capture_output=True, text=True, timeout=timeout)
    return result.returncode, result.stdout, result.stderr

ghcalls.RUNNER = run
condition = {"pr": "example/project#7", "is": "green"}
for digit, expected in [("a", "failed"), ("b", "green")]:
    Path("head").write_text(digit * 40)
    ghcalls.reset()
    assert startwhen._check_prs([("thread", condition)]), condition
    assert condition["checks"] == expected, condition
    assert bool(condition.get("met")) == (expected == "green"), condition
"""
            env = dict(os.environ, BOARD_DATA=str(root / "data"), PYTHONPATH=str(Path(__file__).resolve().parents[1]))
            subprocess.run([sys.executable, "-c", poll], cwd=root, env=env, check=True, timeout=30)

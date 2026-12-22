"""Stand-in for ssh: records the call (argv, and the length of what came on stdin) in FAKE_LOG, then runs the remote
command with `sh -c` locally, with every absolute machine path moved under FAKE_ROOT and chown/systemctl replaced by
recorders in FAKE_BIN. Never reaches a machine."""
import json
import os
import re
import subprocess
import sys

args = sys.argv[1:]
data = sys.stdin.buffer.read()
host = args[args.index("--") + 1]
command = args[args.index("--") + 2]
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"tool": "ssh", "argv": args, "stdin_bytes": len(data)}) + "\n")
if os.environ.get("FAKE_SSH_ECHO"):
    sys.stderr.write("remote said: " + data.decode() + "\n")
    sys.exit(1)
root = os.path.join(os.environ["FAKE_ROOT"], host)
local = re.sub(r"(?<![\w.])/(etc|home|usr)/", lambda m: root + "/" + m.group(1) + "/", command)
env = dict(os.environ, PATH=os.environ["FAKE_BIN"] + os.pathsep + os.environ.get("PATH", ""))
sys.exit(subprocess.run(["sh", "-c", local], input=data, env=env, check=False).returncode)

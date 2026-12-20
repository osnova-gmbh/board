"""A stand-in for Codex's cloud-only client (codex-exec): `--help` names the cloud flags; a run reads its prompt from
stdin, keeps it and its arguments in the files FAKE_CODEX_CTL names, and answers as the control file's "mode" says:
  ok     a cloud task starts and finishes with an answer
  noenv  the launch fails as when the repository's org has no Codex GitHub App (no environment for the repository)"""
import json
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")
if "--help" in sys.argv:
    print("Usage: codex-exec [OPTIONS] --cloud --json --env <ENV> --model <MODEL>")
    raise SystemExit(0)
ctl = json.load(open(os.environ["FAKE_CODEX_CTL"], encoding="utf-8"))
sys.stdin.reconfigure(encoding="utf-8", newline="")
prompt = sys.stdin.read()
with open(ctl["stdin"], "w", encoding="utf-8") as f:
    f.write(prompt)
with open(ctl["args"], "w", encoding="utf-8") as f:
    json.dump(sys.argv[1:], f)
if ctl.get("mode") == "noenv":
    print(json.dumps({"type": "error", "message": "No cloud environment found for github.com/osnova-gmbh/board: "
                                                  "install the ChatGPT Codex Connector GitHub App on the organization"}), flush=True)
    raise SystemExit(1)
print(json.dumps({"type": "thread.started", "thread_id": "019f0000-0000-7000-8000-00000000c0de"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "picked it up on codex; tests pass"}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 7}}), flush=True)

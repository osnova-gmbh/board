"""Which permission cards reached the user, and which of them did not have to: the figures of docs/card-audit.md,
re-derived from a copy of the board's state.json and decisions.jsonl. Read-only: it writes nothing and runs no command.
The copy is made with full share mode (the live board keeps the files open); on Windows, in PowerShell:
    $in = [IO.File]::Open("data\\state.json", 'Open', 'Read', 7); $out = [IO.File]::Create("$env:TEMP\\state.json"); $in.CopyTo($out)
Run:  python -I tests\\cards_reached_user_replay.py STATE_COPY DECISIONS_COPY [FROM [TO]]
      (FROM and TO as 2026-12-10T12:00:00Z; the policy is the one BOARD_POLICY names, a preset or a file; default hands-off)
What it counts, mechanically (no judgement):
  - the orchestrator's decisions on commands put to it ("step" in decisions.jsonl), by verdict;
  - the cards that reached the user: a card nobody but a person answered, or that waited for one 25 minutes unanswered;
  - of those: how many the orchestrator never looked at, how many repeat a command already carded in the same thread,
    how many are a remote-branch delete, and how many today's rules would no longer send to the user at all.
Which of the cards were needed is a judgement the audit makes by reading each one; this prints the commands' first words
so that it can be repeated."""
import json
import os
import pathlib
import sys
from collections import Counter

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
os.environ.setdefault("BOARD_POLICY", "hands-off")
from board import policy


def main(argv):
    state_path, decisions_path = argv[1], argv[2]
    lo = argv[3] if len(argv) > 3 else ""
    hi = argv[4] if len(argv) > 4 else "9999"
    state = json.loads(pathlib.Path(state_path).read_text(encoding="utf-8"))
    decisions = [json.loads(x) for x in pathlib.Path(decisions_path).read_text(encoding="utf-8").splitlines() if x.strip()]
    steps = [d for d in decisions if d.get("decision") == "step" and lo <= d.get("at", "") <= hi]
    print(f"window {lo or 'start'} .. {hi if hi != '9999' else 'end'}")
    print("orchestrator decisions on commands put to it:", len(steps), dict(Counter(d.get("verdict") for d in steps)),
          "(second looks:", sum(1 for d in steps if d.get("check")), ")")
    cards = [p for p in state.get("permissions", []) if lo <= p.get("at", "") <= hi
             and ((not p.get("auto")) or p.get("state") == "unanswered" or p.get("by") == "no answer")]
    print("cards that reached the user:", len(cards), dict(Counter(p.get("state") for p in cards)))
    print("  by kind:", dict(Counter(",".join((p.get("policy") or {}).get("classes") or []) for p in cards)))
    seen: dict[tuple[str, str], int] = {}
    never_looked = repeats = branch_deletes = gone_today = 0
    for p in cards:
        command = str((p.get("input") or {}).get("command") or "")
        why = str((p.get("policy") or {}).get("why") or "")
        key = (str(p.get("thread")), " ".join(command.split())[:200])
        repeat = key in seen and bool(command)
        seen[key] = seen.get(key, 0) + 1
        looked = "(the orchestrator checked:" in why
        delete = "push" in command and ("--delete" in command or " origin :" in command)
        cwd = str((state.get("threads", {}).get(p.get("thread")) or {}).get("cwd") or "")
        verdict = policy.command_verdict(command, cwd).action if command else "-"
        never_looked += not looked
        repeats += repeat
        branch_deletes += delete
        gone_today += bool(command) and verdict != "user"
        print(f"  {p.get('at', '')[5:16]} {p.get('thread')!s:5} {str(p.get('state'))[:6]:6} "
              f"{'looked' if looked else 'NOT-LOOKED':10} {'repeat' if repeat else '      '} {'delete' if delete else '      '} "
              f"today={verdict:12} {command[:60]!r}")
    print(f"never looked at by the orchestrator: {never_looked}; repeats of a carded command: {repeats}; "
          f"remote-branch deletes: {branch_deletes}; no longer the user's by today's rules: {gone_today}")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    main(sys.argv)

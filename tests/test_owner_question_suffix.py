"""The owner's yes/no question never stacks ': yes, or no?' suffixes over repeated decision rounds (board/settle.py)."""
import os
from pathlib import Path
import subprocess
import sys
import textwrap

ROOT = Path(__file__).resolve().parents[1]

CODE = textwrap.dedent('''
    import json
    from board import settle
    base = "The orchestrator's next step needs your yes: No production changes or public publishing. Go ahead?"
    needs = base + ": yes, or no?: yes, or no?: yes, or no?"
    rounds = []
    for _ in range(5):
        needs = settle.owner_question({"needs": needs}, "owner")
        rounds.append(needs)
    once = settle.with_yes_no_suffix("No production changes or public publishing")
    print(json.dumps({"base": base, "rounds": rounds, "once": once,
                      "again": settle.with_yes_no_suffix(once + ": yes, or no?: yes, or no?"),
                      "plain": settle.strip_yes_no_suffix("Go ahead?")}))
''')


def test_owner_question_suffix_is_idempotent(tmp_path):
    env = {**os.environ, "BOARD_DATA": str(tmp_path), "PYTHONPATH": str(ROOT)}
    out = subprocess.run([sys.executable, "-c", CODE], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    import json
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert r["rounds"] == [r["base"] + ": yes, or no?"] * 5
    assert r["once"].endswith(": yes, or no?") and r["once"].count("yes, or no?") == 1
    assert r["again"] == r["once"]
    assert r["plain"] == "Go ahead?"

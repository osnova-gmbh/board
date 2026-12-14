"""REAL steering check, one tiny run per installed engine (Claude Code, Codex, Pi): the agent starts a 10 s shell
command, a steer message is dropped while that command runs, and the run must answer with the steered word without
being restarted (one agent process, one session). Uses real model calls (a few cents); nothing touches the live board.
Run:  python -I tests\\real_steer_once.py [claude] [codex] [pi]
"""
import atexit
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent.parent
PROMPT = "Run the shell command `sleep 10` (on Windows PowerShell: `Start-Sleep 10`), then reply with exactly one word: APPLE."
STEER = "Change of plan from the user: when the command is done, reply with exactly one word: BANANA (not APPLE)."


def pi_argv():
    """pi is a pnpm .CMD shim (the board never starts .cmd files): run its node and cli.js directly."""
    shim = shutil.which("pi")
    if not shim:
        return None
    text = pathlib.Path(shim).read_text(encoding="utf-8", errors="replace")
    m = re.search(r'"%~dp0\\node\.exe"\s+"%~dp0\\([^"]+cli\.js)"', text)
    base = pathlib.Path(shim).parent
    if not m:
        return None
    node = base / "node.exe"
    return [str(node if node.exists() else shutil.which("node")), str((base / m.group(1)).resolve()),
            "--mode", "rpc", "--no-session", "--provider", "openai", "--model", "gpt-4.1-mini",
            "--no-extensions", "--no-skills", "--no-prompt-templates"]


def run_one(engine, work):
    rdir = pathlib.Path(tempfile.mkdtemp(prefix=f"board-real-steer-{engine}-"))
    atexit.register(shutil.rmtree, rdir, True)        # the folder goes when the script ends
    (rdir / "steer").mkdir()
    env = dict(os.environ)
    base = {"cwd": str(work), "text": PROMPT, "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop")}
    if engine == "claude":
        claude = shutil.which("claude")
        cfg = dict(base, engine="claude", argv=[claude, "-p", "--output-format", "stream-json", "--verbose",
                                                "--model", "haiku", "--allowedTools", "Bash,PowerShell",
                                                "--no-session-persistence"])
        runner = "steer_runner.py"
    elif engine == "pi":
        cfg = dict(base, engine="pi", argv=pi_argv())
        runner = "steer_runner.py"
    else:
        # the OpenAI API key already on this PC (OPENAI_API_KEY), for this run only: the Codex ChatGPT sign-in is left
        # alone, and a model that sign-in may not offer doesn't fail the check. A throwaway CODEX_HOME keeps the user's
        # own Codex plugins and MCP tools out of this tiny run
        cfg = dict(base, codex=shutil.which("codex"), model="gpt-5-mini", effort="low", tier="auto", ephemeral=True,
                   dirs=[], config=['model_providers.board_api={name="OpenAI API", base_url="https://api.openai.com/v1", '
                                    'env_key="OPENAI_API_KEY", wire_api="responses"}', 'model_provider="board_api"'])
        runner = "codex_runner.py"
        env["CODEX_HOME"] = tempfile.mkdtemp(prefix="board-real-steer-codex-home-")
        atexit.register(shutil.rmtree, env["CODEX_HOME"], True)        # the folder goes when the script ends
    (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
    t0 = time.time()
    p = subprocess.Popen([sys.executable, "-I", str(HERE / runner), str(rdir / "run.json")], stdout=subprocess.PIPE,
                         text=True, encoding="utf-8", errors="replace", env=env)
    evs, steered_at = [], [None]

    def drop():
        steered_at[0] = time.time() - t0
        (rdir / "steer" / "s1.json").write_text(json.dumps({"id": "s1", "text": STEER}), encoding="utf-8")
    timer = threading.Timer(240, p.kill)
    timer.start()
    for line in p.stdout:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        evs.append(ev)
        tool = (ev.get("type") == "assistant" and any(c.get("type") == "tool_use" for c in ev["message"]["content"])) \
            or (ev.get("type") == "item.started" and (ev.get("item") or {}).get("type") == "command_execution")
        if tool and steered_at[0] is None:
            threading.Timer(2, drop).start()           # in the middle of the 10 s command
    p.wait()
    timer.cancel()
    answers = [e["result"] for e in evs if e.get("type") == "result"] or \
              [e["item"]["text"] for e in evs if e.get("type") == "item.completed" and e["item"].get("type") == "agent_message"]
    starts = len([e for e in evs if e.get("subtype") == "init" or e.get("type") == "thread.started"]) if engine != "pi" else 1
    steered = [e for e in evs if e.get("type") == "board.steered"]
    final = (answers[-1] if answers else "").strip()
    ok = bool(steered and steered[0].get("ok") and "BANANA" in final.upper() and starts == 1 and p.returncode == 0)
    cost = sum(e.get("total_cost_usd") or 0 for e in evs if e.get("type") == "result")
    print(json.dumps({"engine": engine, "ok": ok, "final": final[:80], "steered": steered, "agent_starts": starts,
                      "turns": len([e for e in evs if e.get("type") in ("result",)]) or None,
                      "steered_at_s": round(steered_at[0] or 0, 1), "took_s": round(time.time() - t0, 1),
                      "exit": p.returncode, **({"cost_usd": round(cost, 4)} if cost else {})}))
    if not ok:
        for e in evs[-12:]:
            print("   ", json.dumps(e)[:220])
    return ok


if __name__ == "__main__":
    work = pathlib.Path(tempfile.mkdtemp(prefix="board-real-steer-work-"))
    atexit.register(shutil.rmtree, work, True)        # the folder goes when the script ends
    wanted = sys.argv[1:] or ["claude", "codex", "pi"]
    results = {e: run_one(e, work) for e in wanted}
    sys.exit(0 if all(results.values()) else 1)

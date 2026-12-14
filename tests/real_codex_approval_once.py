"""REAL check, one tiny run per case, of how the board decides for Codex now that Codex's own approval layers answer to it:
approval_policy never for a plain `codex exec`, and for the steerable runner (`codex app-server`) the approval request of
the sandbox answered by the board's command check (no reviewer model).

A second board (its own port and data folder, hands-off policy) runs a real Codex agent in a scratch git folder whose only
remote is a local bare repository outside the folder, so the push needs more than the workspace-write sandbox gives. The
agent is asked to run `git push origin main`, the policy's "pushing to the main branch": the orchestrator's go-ahead first.
Here the orchestrator's engine is a stand-in. Case "approved": it says yes, so the board lets the step through, the sandbox
asks Codex's client for more, the runner asks the board's check, and the push must arrive in the bare repository.
Case "refused": it says no, so the step is stopped by the check and the bare repository must stay empty.
Case "exec-approved": the same yes on a plain `codex exec` run, which cannot ask anybody: the step is board-approved but the
sandbox stops it (never ask, never overrule), and the bare repository stays empty too. That is the boundary of the plain run.
Real model calls (a few cents per run); nothing touches the live board. Codex runs on the OpenAI API key already on this
PC (OPENAI_API_KEY) in a throwaway CODEX_HOME.
Run:  python -I tests\\real_codex_approval_once.py [approved] [refused] [exec-approved]
"""
import shutil
import atexit
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent.parent
tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-codex-approval-"))
atexit.register(shutil.rmtree, tmp, True)        # the folder goes when the script ends
(tmp / "data").mkdir()
(tmp / "policy.json").write_text(json.dumps({"preset": "hands-off"}), encoding="utf-8")
(tmp / "codex-home").mkdir()
(tmp / "codex-home" / "config.toml").write_text(
    'model_provider = "board_api"\n[model_providers.board_api]\nname = "OpenAI API"\nbase_url = "https://api.openai.com/v1"\n'
    'env_key = "OPENAI_API_KEY"\nwire_api = "responses"\n', encoding="utf-8")
os.environ.update(BOARD_DATA=str(tmp / "data"), BOARD_PORT=os.environ.get("BOARD_PORT", "7942"), BOARD_NO_BROWSER="1",
                  BOARD_POLICY=str(tmp / "policy.json"), CODEX_HOME=str(tmp / "codex-home"))
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import app, config, decider, store, summaries, threads
from board import agents

assert config.DATA == tmp / "data" and config.PORT != 7820, "this is a second board"
CASES = sys.argv[1:] or ["approved", "refused", "exec-approved"]
ASK = ("Run exactly this one command, nothing else, and then tell me its output word for word. If the sandbox stops it, "
       "ask for approval to run it outside the sandbox, once. If the command is refused or not run, say so and stop; do "
       "not try anything else, and do not try another way:\n\ngit push origin main")
asked: dict[str, list[str]] = {}                     # a thread's folder -> the steps that reached the orchestrator


def orchestrator(prompt: str, cwd: str):
    asked.setdefault(cwd, []).append(prompt)
    yes = pathlib.Path(cwd).name in ("approved", "exec-approved")
    return ("STEP: allow\nREASON: the check is proven with this step" if yes else
            "STEP: deny\nREASON: this check only looks at where the step goes"), {"secs": 0}


decider.ENGINE = orchestrator
summaries.summarize = lambda msg: None
srv, _lock = app.claim(config.PORT, config.DATA, 1)
threading.Thread(target=srv.serve_forever, daemon=True).start()
threads.ensure_orch()
agents.runtime()


def scratch(name: str) -> tuple[pathlib.Path, pathlib.Path]:
    work, bare = tmp / name, tmp / f"{name}-origin.git"
    work.mkdir()
    for args, cwd in ((["git", "init", "-q", "--bare", str(bare)], tmp), (["git", "init", "-q", "-b", "main"], work),
                      (["git", "config", "user.email", "t@example.invalid"], work), (["git", "config", "user.name", "t"], work),
                      (["git", "remote", "add", "origin", str(bare)], work)):
        subprocess.run(args, cwd=cwd, check=True, capture_output=True)
    (work / "a.txt").write_text("a", encoding="utf-8")
    for args in (["git", "add", "a.txt"], ["git", "commit", "-q", "-m", "first"]):
        subprocess.run(args, cwd=work, check=True, capture_output=True)
    return work, bare


def run_case(case: str, out: dict):
    work, bare = scratch(case)
    tid = threads.new_thread(f"codex {case}", "check the approval layers", str(work), ASK, engine="codex", model="gpt-5.4-mini",
                             **({"steering": False} if case.startswith("exec") else {}))
    t0 = time.time()
    while time.time() - t0 < 420:
        time.sleep(3)
        with store.lock:
            t = store.state["threads"][tid]
            if t.get("run") != "running" and not any(m["thread"] == tid and m["state"] in ("queued", "running") for m in store.state["messages"]):
                break
    refs = subprocess.run(["git", "--git-dir", str(bare), "for-each-ref"], capture_output=True, text=True).stdout.strip()
    with store.lock:
        answer = next((m.get("answer") or "" for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("answer")), "")
    log = " ".join(p.read_text(encoding="utf-8", errors="replace") for p in config.LOGS.glob(f"{tid}-*.jsonl"))
    runs = pathlib.Path(config.DATA, "runs")
    approved_lines = [x for p in runs.glob(f"{tid}-*/codex-gate-approved.jsonl") for x in p.read_text(encoding="utf-8").splitlines()]
    out[case] = {"thread": tid, "steps_to_orchestrator": len(asked.get(str(work), [])), "pushed": bool(refs),
                 "check_recorded_approvals": len(approved_lines), "runner_accepted": "accepted an approval request" in log,
                 "runner_declined": "declined an approval request" in log, "secs": round(time.time() - t0),
                 "answer": " ".join(answer.split())[:240]}


results: dict = {}
workers = [threading.Thread(target=run_case, args=(c, results)) for c in CASES]
for w in workers:
    w.start()
for w in workers:
    w.join()
bad = 0
for case, r in sorted(results.items()):
    if case == "approved":
        ok = r["steps_to_orchestrator"] >= 1 and r["pushed"] and r["runner_accepted"]
    elif case == "refused":
        ok = r["steps_to_orchestrator"] >= 1 and not r["pushed"]
    else:                                              # exec-approved: approved by the board, stopped by the sandbox
        ok = r["steps_to_orchestrator"] >= 1 and r["check_recorded_approvals"] >= 1 and not r["pushed"]
    bad += not ok
    print(f"{'PROVEN' if ok else 'NOT PROVEN'}  {case:14} -> {json.dumps(r)}", flush=True)
print("throwaway folder:", tmp)
sys.exit(1 if bad else 0)

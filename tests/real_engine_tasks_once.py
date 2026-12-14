"""REAL check, one tiny task per engine the board starts (Codex, Antigravity, Pi, and Claude when named): the agent
creates a file, runs a test that reads it, and answers with the test's output. A second board (its own port and data
folder, a copy of the hands-off policy, no browser) starts a thread per engine in a scratch folder; afterwards this
script checks the three things on disk: the file's content, a real run of the test, and the thread's answer.
Real model calls (a few cents per engine); nothing touches the live board. Codex runs on the OpenAI API key already on
this PC (OPENAI_API_KEY) in a throwaway CODEX_HOME. Pass --keep to leave the throwaway folder.
Run:  python -I tests\\real_engine_tasks_once.py [codex] [antigravity] [pi] [claude]
"""
import atexit
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent.parent
KEEP = "--keep" in sys.argv
tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-engine-tasks-"))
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
from board import agents, app, config, decider, store, summaries, threads

assert config.DATA == tmp / "data" and config.PORT != 7820, "this is a second board"
ENGINES = [a for a in sys.argv[1:] if not a.startswith("--")] or ["codex", "antigravity", "pi"]
TASK = ("In this folder: 1. create the file proof.txt containing exactly the word {word} and nothing else. "
        "2. run `python test_proof.py` (it checks proof.txt). 3. answer with the test's output, word for word. "
        "Do nothing else.")
TEST = ("import pathlib\nt = pathlib.Path(__file__).with_name('proof.txt').read_text().strip()\n"
        "assert t == '{word}', repr(t)\nprint('TEST PASSED', t)\n")


def orchestrator_says_no(prompt: str, cwd: str):
    return "STEP: deny\nREASON: not needed for this check", {"secs": 0}


decider.ENGINE = orchestrator_says_no
summaries.summarize = lambda msg: None
srv, _lock = app.claim(config.PORT, config.DATA, 1)
threading.Thread(target=srv.serve_forever, daemon=True).start()
threads.ensure_orch()
agents.runtime()


def run_case(engine: str, out: dict):
    word = f"proof-{engine}"
    work = tmp / engine
    work.mkdir()
    (work / "test_proof.py").write_text(TEST.format(word=word), encoding="utf-8")
    model = {"codex": "gpt-5.4-mini", "claude": "haiku"}.get(engine, "")
    tid = threads.new_thread(f"{engine} task", "tiny task", str(work), TASK.format(word=word), engine=engine,
                             **({"model": model} if model else {}))
    t0 = time.time()
    while time.time() - t0 < 420:
        time.sleep(3)
        with store.lock:
            t = store.state["threads"][tid]
            if t.get("run") != "running" and not any(m["thread"] == tid and m["state"] in ("queued", "running") for m in store.state["messages"]):
                break
    with store.lock:
        th = dict(store.state["threads"][tid])
        answer = next((m.get("answer") or "" for m in reversed(store.state["messages"]) if m["thread"] == tid and m.get("answer")), "")
    proof = work / "proof.txt"
    content = proof.read_text(encoding="utf-8") if proof.exists() else None
    test = subprocess.run([sys.executable, "-I", "test_proof.py"], cwd=work, capture_output=True, text=True)
    out[engine] = {"thread": tid, "secs": round(time.time() - t0), "file_content": content,
                   "test_rerun": (test.stdout + test.stderr).strip(), "run_state": th.get("run"), "model": th.get("model"),
                   "answer": " ".join(answer.split())[:300],
                   "ok": content is not None and content.strip() == word and test.returncode == 0 and "TEST PASSED" in answer}


results: dict = {}
workers = [threading.Thread(target=run_case, args=(e, results)) for e in ENGINES]
for w in workers:
    w.start()
for w in workers:
    w.join()
bad = 0
for engine, r in sorted(results.items()):
    bad += not r["ok"]
    print(f"{'WORKS' if r['ok'] else 'DOES NOT'}  {engine:12} -> {json.dumps(r)}", flush=True)
print("throwaway folder:", tmp)
if not KEEP:
    srv.shutdown()
    srv.server_close()
    shutil.rmtree(tmp, ignore_errors=True)
sys.exit(1 if bad else 0)

"""REAL measurement of the orchestrator's intake runs on a SECOND board (its own port, data folder and settings; nothing
touches a live board): one main conversation with some history, a long busy turn of its main run, and three intake runs
in a row during that turn, each asked the same question: a fork of the main conversation, a separate fresh run (the
setting orch_intake_fork off), a fork again. Prints each run's own cost and its token use. A fork must answer from
the history (it names the file read first) and read it from the prompt cache; the separate run has no history.

Real model calls on the orchestrator's model: a few dollars in all. Run:  python -I tests\\real_intake_fork_once.py [port]
"""
import shutil
import atexit
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent.parent
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 7937
D = pathlib.Path(tempfile.mkdtemp(prefix="board-intake-fork-"))
atexit.register(shutil.rmtree, D, True)        # the folder goes when the script ends
TOKEN = f"intake-fork-{PORT}-{os.getpid()}"
SETTINGS = D / "settings.json"


def settings(fork: bool) -> None:
    SETTINGS.write_text(json.dumps({"agents": "claude", "orch_intake_fork": fork}), encoding="utf-8")


def post(path: str, body: dict) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{PORT}",
                                          "Cookie": f"board_session_{PORT}={TOKEN}"})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())  # noqa: S310 (the second board, on 127.0.0.1)


def state() -> dict:
    for _ in range(5):
        try:
            return json.loads((D / "data" / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            time.sleep(0.5)
    return {}


def message(part: str) -> dict:
    return next((m for m in state().get("messages", []) if part in (m.get("text") or "")), {})


def finished(part: str) -> dict:
    """The message whose text has `part`, once it is answered, failed or given back; else {}."""
    m = message(part)
    return m if m.get("state") in ("answered", "failed") or m.get("answeredAt") or m.get("intakeFailed") else {}


def wait(pred, limit: float, what: str):
    t0 = time.time()
    while time.time() - t0 < limit:
        v = pred()
        if v:
            return v
        time.sleep(3)
    raise SystemExit(f"timeout: {what}")


def main() -> None:
    settings(True)
    (D / "policy.json").write_text((HERE / "policy.example.json").read_text(encoding="utf-8"), encoding="utf-8")
    env = dict(os.environ, BOARD_PORT=str(PORT), BOARD_DATA=str(D / "data"), BOARD_NO_BROWSER="1", BOARD_SESSION=TOKEN,
               BOARD_SETTINGS=str(SETTINGS), BOARD_AUTHORITY=str(D / "no-authority.md"), BOARD_INTAKE_SETTLE="3",
               BOARD_POLICY=str(D / "policy.json"))
    srv = subprocess.Popen([sys.executable, "-I", "server.py"], cwd=str(HERE), env=env,
                           stdout=open(D / "server.out", "w"), stderr=subprocess.STDOUT)
    try:
        wait(lambda: state().get("threads", {}).get("ORCH"), 60, "board start")
        post("/api/send", {"thread": "ORCH", "text": (
            "MEASUREMENT RUN (not a real task; make no thread, send nothing to any thread, change nothing). Read these "
            "files completely with the Read tool: board/intake.py, board/orch.py, board/steer.py and README.md. Then "
            "reply with one line: READ plus the name of the file you read FIRST.")})
        m1 = wait(lambda: finished("MEASUREMENT RUN (not"), 600, "run 1")
        print("run 1:", m1.get("state"), m1.get("cost"))
        post("/api/send", {"thread": "ORCH", "text": (
            "MEASUREMENT RUN 2 (not a real task). Run this one shell command and wait for it: "
            "python -c \"import time; time.sleep(420)\"  Then reply with one line: SLEPT.")})
        wait(lambda: message("MEASUREMENT RUN 2").get("state") == "running", 120, "run 2")
        time.sleep(20)                                    # the long step is under way
        for i, fork in enumerate((True, False, True), 1):
            settings(fork)
            post("/api/send", {"thread": "ORCH", "text": (
                f"MEASUREMENT QUESTION {i} (not a real task; make no thread, send nothing): from your history, which "
                "file did you read first in this conversation? One line; if you have no such history, say NO HISTORY.")})
            m = wait(lambda i=i: finished(f"MEASUREMENT QUESTION {i}"), 600, f"intake {i}")
            print(f"intake {i} fork={fork}:", m.get("state"), "|", (m.get("answer") or "")[:120].replace("\n", " "))
        time.sleep(2)
        for line in (D / "data" / "decisions.jsonl").read_text(encoding="utf-8").splitlines():
            r = json.loads(line) if line.strip() else {}
            if str(r.get("decision", "")).startswith("intake-"):
                print(json.dumps({k: r.get(k) for k in ("decision", "run", "fork", "cost", "costReported", "tokens",
                                                       "reason") if r.get(k) is not None}))
    finally:
        try:
            post("/api/stop", {"thread": "ORCH"})         # the main run's long step ends with it
        except Exception:
            pass
        srv.terminate()
        print("data folder:", D)


if __name__ == "__main__":
    main()

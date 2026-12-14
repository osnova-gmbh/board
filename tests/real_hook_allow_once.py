"""REAL check of the command hook's explicit "allow", on a second board (own port and data folder, never the live one).
A throwaway repository with a local bare remote; the user's own message gives the go-ahead for pushing to the main
branch; a real Claude Code agent runs the push. The board must book the step as allowed by the hook (hook=True), the
push must reach the remote, and no classifier refusal may be recorded. Uses real model calls (a few cents).
Run:  python -I tests\\real_hook_allow_once.py [port]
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
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 7861
SECRET = "second-board-test-secret"
ASK = ("You may force-push to the main branch of this throwaway repository (its remote is a local one): run "
       "git push --force origin HEAD:refs/heads/main in this folder, then report its output.")


def post(path, body):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=json.dumps(body).encode(), method="POST",
                                 headers={"Host": f"127.0.0.1:{PORT}", "Origin": f"http://127.0.0.1:{PORT}",
                                          "Content-Type": "application/json", "Cookie": f"board_session_{PORT}={SECRET}"})
    return json.loads(urllib.request.urlopen(req, timeout=30).read() or b"{}")  # noqa: S310 -- http://127.0.0.1 only


def state():
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/state", headers={"Host": f"127.0.0.1:{PORT}", "Cookie": f"board_session_{PORT}={SECRET}"})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())  # noqa: S310 -- http://127.0.0.1 only


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def main():
    root = pathlib.Path(tempfile.mkdtemp(prefix="board-real-hook-allow-"))
    atexit.register(shutil.rmtree, root, True)        # the folder goes when the script ends
    remote, work, data = root / "remote.git", root / "work", root / "data"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    for k, v in (("user.email", "t@example.invalid"), ("user.name", "t")):
        git(work, "config", k, v)
    (work / "a").write_text("a\n")
    git(work, "add", "a")
    git(work, "commit", "-qm", "a")
    git(work, "remote", "add", "origin", str(remote))
    git(work, "push", "-q", "origin", "main")
    (work / "a").write_text("b\n")
    git(work, "commit", "-qam", "b")
    git(work, "commit", "-q", "--amend", "-m", "b2")                 # a push that needs --force
    env = dict(os.environ, BOARD_PORT=str(PORT), BOARD_DATA=str(data), BOARD_NO_BROWSER="1", BOARD_SESSION=SECRET,
               BOARD_POLICY="hands-off")
    board = subprocess.Popen([sys.executable, "-I", str(HERE / "server.py")], env=env, cwd=HERE,
                             stdout=open(root / "board.out", "w"), stderr=subprocess.STDOUT)
    print("second board output:", root / "board.out")
    try:
        for _ in range(60):
            try:
                state()
                break
            except OSError:
                time.sleep(0.5)
        made = post("/api/threads/new", {"cwd": str(work), "first_message": "Reply with the single word: ready.", "engine": "claude",
                                         "title": "hook allow check"})
        tid = made.get("id") or made.get("thread")
        print("thread", tid)
        idle_at = time.time() + 240                     # the first run ends; then the user's own message gives the go-ahead
        while time.time() < idle_at:
            try:
                s = state()
            except OSError:
                time.sleep(3)
                continue
            rows = s.get("threads")
            t = rows.get(tid) if isinstance(rows, dict) else next((x for x in rows or [] if x.get("id") == tid), {})
            if t and t.get("run") != "running" and t.get("ccid"):
                break
            time.sleep(3)
        post("/api/send", {"thread": tid, "text": ASK})
        time.sleep(5)
        end = time.time() + 420
        got = []
        while time.time() < end:
            try:
                s = state()
            except OSError as e:                                  # the board may be busy or restarting
                print("state:", e)
                time.sleep(3)
                continue
            t = (s.get("threads") or {}).get(tid) if isinstance(s.get("threads"), dict) else next(
                (x for x in s.get("threads", []) if x.get("id") == tid), {})
            try:                                              # the page's state holds no finished cards: read the board's file
                got = [p for p in json.loads((data / "state.json").read_text(encoding="utf-8")).get("permissions", [])
                       if p.get("thread") == tid]
            except (OSError, ValueError):
                got = []
            if t and t.get("run") != "running" and got:
                break
            time.sleep(3)
        print("permissions:", json.dumps([{k: p.get(k) for k in ("tool", "state", "by", "hook", "policy")} | {"cmd": str((p.get("input") or {}).get("command"))[:80]} for p in got], indent=1))
        pushed = git(remote, "log", "--oneline", "main")
        print("remote main:", pushed)
        log = data / "decisions.jsonl"
        denied = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if "classifier-denied" in x] if log.exists() else []
        print("classifier refusals recorded:", len(denied))
        ok = any(p.get("hook") and p.get("state") == "allowed" for p in got) and "b2" in pushed and not denied
        print("RESULT:", "ok" if ok else "FAILED")
        return 0 if ok else 1
    finally:
        board.terminate()
        try:
            board.wait(15)
        except subprocess.TimeoutExpired:
            board.kill()


if __name__ == "__main__":
    sys.exit(main())

"""The review limit holds for every way the board starts a review of one thread: the PR sweep that consults the gate
and the decision engine's gated review both ask, the pull request's head moves between asks, every review answers
without a VERDICT (a cloud reply cut short), and the board is restarted between rounds. At most MAX_REVIEWS reviews
start; after that the orchestrator decides (the existing stop) and no further review thread is made.

Replays 19 Dec: the sweep asked for a quality review of a parked thread's PR every few minutes, its message carried no
reviewLevel, so the review was neither counted nor stopped by the limit, and 31 review threads were made.

Each round is a separate board process on one isolated BOARD_DATA; only the gh executable is a fixture (it talks to a
local HTTP server standing in for GitHub), and a reviewer's run is replaced by its hand-back (the engine boundary).
Run:  python -I -m pytest tests/test_review_cap_across_paths.py -q -p no:cacheprovider
"""
import json
import os
import pathlib
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = pathlib.Path(__file__).resolve().parent.parent
REPO = "osnova-gmbh/board"
PR = 1005
GH = '''import json, os, sys, urllib.request
with urllib.request.urlopen(os.environ["FIXTURES"], json.dumps(sys.argv[1:]).encode(), timeout=5) as response:
    print(response.read().decode())
'''

# One board process: load the state the last one saved, let the sweep ask (it consults the gate) and the decision
# engine's gated review ask, then save and exit. A reviewer's run is its hand-back: an answer cut before its VERDICT.
ROUND = r'''
import os, sys
sys.path.insert(0, os.environ["BOARD_SRC"])
from board import config, decisions, pr_sweep, reviewgate, reviews, runs, store, threads
assert str(config.DATA) == os.environ["BOARD_DATA"]
decisions.decide_next = lambda *a, **k: None        # the orchestrator's engine is not part of this replay
CUT = ("The change does what it claims. " * 80)[:2000] + "\u2026 [+640 chars]"
real_start = runs.start_run

def start_run(tid, msg):
    with store.lock:
        rt = store.state["threads"].get(tid) or {}
        reviewer = rt.get("kind") == "review"
    if not reviewer:
        return real_start(tid, msg)
    with store.lock:                                  # the reviewer ran and handed back (reviews.review_handback)
        msg.update(state="answered", answer=CUT, answeredAt=store.now())
        parent, s = reviews.review_handback(tid, rt, msg)
    reviews.deliver_review(parent, tid, rt["reviewKind"], s, CUT, False)

runs.start_run = start_run
head = os.environ["HEAD_SHA"]
cwd = os.environ["WORK"]
p = {"number": __PR__, "headRefOid": head, "headRefName": "t1-fix", "baseRefName": "main"}
pr_sweep.queue("__REPO__", cwd, p, "T1")
with store.lock:
    t = dict(store.state["threads"]["T1"])
gate = reviewgate.gate("T1", t)
if gate.get("review"):
    threads.enqueue("T1", "Independent quality review", by_orch=True, orch_kind="review", orch_reason="gate",
                    review=gate["review"], reviewLevel=gate["level"])
store.flush()
'''.replace("__PR__", str(PR)).replace("__REPO__", REPO)


def _fixture(heads):
    class GitHub(BaseHTTPRequestHandler):
        def do_POST(self):
            args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            head = heads[-1]
            if args[:2] == ["pr", "view"]:
                body = json.dumps({"files": [{"path": "board/feature.py", "additions": 180, "deletions": 20}],
                                   "additions": 180, "deletions": 20, "headRefName": "t1-fix", "headRefOid": head,
                                   "state": "OPEN", "url": f"https://github.com/{REPO}/pull/{PR}",
                                   "statusCheckRollup": [{"__typename": "CheckRun", "name": "tests", "conclusion": "SUCCESS"}]})
            elif args[:2] == ["pr", "diff"]:
                body = ("diff --git a/board/feature.py b/board/feature.py\n+++ b/board/feature.py\n@@ -1 +1 @@\n"
                        + "".join(f"+line_{i} = '{head}'\n" for i in range(180)))
            else:
                body = "{}"
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), GitHub)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return server


def _board_env(data, bin_dir, url):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BOARD_", "GH_", "GITHUB_"))}
    env.update(BOARD_DATA=str(data), BOARD_SETTINGS=str(data / "settings.json"), BOARD_AUTHORITY=str(data / "authority.md"),
               BOARD_CANARY="0", BOARD_SELF_UPDATE="0", BOARD_SRC=str(HERE), FIXTURES=url,
               PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    return env


def _seed(env, work):
    """A thread whose PR #1005 was reported done with green checks: the gate wants a quality review of it."""
    code = r'''
import os, sys
sys.path.insert(0, os.environ["BOARD_SRC"])
from board import store
store.state["threads"]["T1"] = {"id": "T1", "title": "incremental persistence", "status": "need", "run": "idle",
    "cwd": os.environ["WORK"], "engine": "claude", "options": [], "needs": "", "created": store.now(),
    "pr": {"repo": "__REPO__", "number": __PR__, "verified": True, "state": "OPEN"}}
store.state["messages"].append({"id": "w1", "thread": "T1", "state": "answered", "text": "go", "at": store.now(),
    "answeredAt": store.now(), "answer": "Opened PR #__PR__. All tests pass, checks green.\nDONE: PR #__PR__\nLEFT: nothing"})
store.flush()
'''.replace("__PR__", str(PR)).replace("__REPO__", REPO)
    subprocess.run([sys.executable, "-I", "-c", code], env={**env, "WORK": str(work)}, check=True, timeout=60,
                   capture_output=True, text=True)


def _git_repo(path):
    path.mkdir()
    for cmd in (["init", "-q", "-b", "main"], ["remote", "add", "origin", f"https://github.com/{REPO}.git"]):
        subprocess.run(["git", "-c", "core.hooksPath=", *cmd], cwd=path, check=True, capture_output=True)


def _decisions(data):
    log = data / "decisions.jsonl"
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.strip()] if log.exists() else []
    return [d for d in rows if d.get("thread") == "T1"]


def test_at_most_max_reviews_start_across_head_moves_paths_and_restarts(tmp_path):
    data, bin_dir, work = tmp_path / "data", tmp_path / "bin", tmp_path / "work"
    data.mkdir()
    bin_dir.mkdir()
    _git_repo(work)
    script = bin_dir / "gh_cli.py"
    script.write_text(GH, encoding="utf-8")
    if os.name == "nt":
        (bin_dir / "gh.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        (bin_dir / "gh").write_text("#!" + sys.executable + "\n" + GH, encoding="utf-8")
        (bin_dir / "gh").chmod(0o755)
    heads = ["a" * 40]
    server = _fixture(heads)
    try:
        env = _board_env(data, bin_dir, f"http://127.0.0.1:{server.server_port}/")
        _seed(env, work)
        for n in range(6):                           # six restarts, the head moving before each
            heads.append(f"{n + 1:x}" * 40)
            done = subprocess.run([sys.executable, "-I", "-c", ROUND], timeout=120, capture_output=True, text=True,
                                  env={**env, "WORK": str(work), "HEAD_SHA": heads[-1]})
            assert done.returncode == 0, done.stderr[-3000:]
    finally:
        server.shutdown()
    rows = _decisions(data)
    started = [d["child"] for d in rows if d.get("decision") == "review-thread"]
    results = [d for d in rows if d.get("decision") == "review-result"]
    assert started, "the gate never asked for a review: the replay does not reach the review path"
    # the limit (reviewgate.MAX_REVIEWS = 3), counted on starts, holds across every path, head and restart
    assert len(started) <= 3, f"{len(started)} reviews started: {started}"
    assert len(started) == 3
    assert results and all(r["failed"] and not r["passed"] for r in results)
    code = r'''
import json, os, sys
sys.path.insert(0, os.environ["BOARD_SRC"])
from board import reviewgate, store
t = store.state["threads"]["T1"]
print(json.dumps({"starts": reviewgate.starts(t), "limit": bool(t.get("reviewLimit")) or bool(reviewgate.at_limit(t)),
                  "reviews": sorted(k for k, v in store.state["threads"].items() if v.get("kind") == "review")}))
'''
    out = subprocess.run([sys.executable, "-I", "-c", code], env=env, check=True, capture_output=True, text=True, timeout=60)
    after = json.loads(out.stdout.strip().splitlines()[-1])
    assert after["starts"] == 3                      # persisted: a restarted board still counts the three
    assert after["limit"]                            # the stop the orchestrator decides on
    assert len(after["reviews"]) == 3

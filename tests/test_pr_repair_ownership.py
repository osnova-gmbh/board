"""A board starts a repair thread only for a pull request that one of its own threads has, or that nobody has.

One real board process sweeps one repository through the real gh client against a local GitHub stand-in: a pull
request that a thread on another board is working on, one that is already merged, one that is already closed, one of
this board's own threads, and one that nobody has touched for longer than the stale limit."""
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_pr_sweep import REPO, _install_fake_gh, _scenario_process_options, pull

OLD = "2025-01-01T00:00:00Z"
FOREIGN, MERGED, CLOSED, OWN, ABANDONED = 1322, 1325, 1326, 1343, 1357


def _stamp(ago_s):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago_s))


def _pulls():
    conflict = {"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
    return [
        # a thread on another board is working on it: pushed ten minutes ago, no thread here has it
        pull(FOREIGN, headRefName="feat/other-board", headRefOid="a" * 40, updatedAt=_stamp(600), **conflict),
        # the open list still shows these two, GitHub already has them merged and closed
        pull(MERGED, headRefName="feat/already-merged", headRefOid="b" * 40, updatedAt=OLD, **conflict),
        pull(CLOSED, headRefName="feat/already-closed", headRefOid="c" * 40, updatedAt=OLD, **conflict),
        # a thread of this board opened it
        pull(OWN, headRefName="feat/own-thread", headRefOid="d" * 40, updatedAt=_stamp(600), **conflict),
        # nobody has pushed to it for far longer than the stale limit
        pull(ABANDONED, headRefName="feat/abandoned", headRefOid="e" * 40, updatedAt=OLD, **conflict),
    ]


def test_repairs_only_own_or_ownerless_open_prs(tmp_path):
    pulls = _pulls()
    now_state = {MERGED: "MERGED", CLOSED: "CLOSED"}
    calls = []

    class GitHub(BaseHTTPRequestHandler):
        wbufsize = 65536
        disable_nagle_algorithm = True

        def do_POST(self):
            args = self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8").split("\0")
            calls.append(args)
            data = {}
            if args[:2] == ["pr", "list"]:
                data = pulls
            elif args[:2] == ["pr", "view"]:
                num = int(args[2])
                data = {**next(p for p in pulls if p["number"] == num), "state": now_state.get(num, "OPEN")}
            elif f"repos/{REPO}" in args:
                data = {"default_branch": "main"}
            elif "/files?" in str(args):
                data = [{"filename": "board/pr_sweep.py"}]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), GitHub)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    worker.start()
    try:
        _install_fake_gh(tmp_path)
        policy_file = tmp_path / "policy.json"
        policy_file.write_text(json.dumps({"own_orgs": ["osnova-gmbh"], "repo_rules": [{"repo": REPO, "allow": ["admin-merge"]}]}))
        env = dict(
            os.environ,
            BOARD_POLICY=str(policy_file),
            BOARD_DATA=str(tmp_path / "data"),
            BOARD_SETTINGS=str(tmp_path / "settings"),
            FIXTURES=f"http://127.0.0.1:{server.server_port}",
            PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
            BOARD_AGY=sys.executable,
            OWNERSHIP_SCENARIO="1",
        )
        subprocess.run([sys.executable, "-I", __file__], env=env, cwd=tmp_path, check=True, timeout=90, **_scenario_process_options())
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def _run_scenario():
    from board import ciwatch, config, ownbranches, quiet, store
    quiet.RESTARTING.set()
    folder = pathlib.Path.cwd() / "board-repo"
    folder.mkdir(parents=True)
    subprocess.run(["git", *config.GIT_SAFE, "init", "-q"], cwd=folder, check=True)
    subprocess.run(["git", *config.GIT_SAFE, "remote", "add", "origin", f"https://github.com/{REPO}.git"], cwd=folder, check=True)
    config.SETTINGS_FILE.write_text(json.dumps({"default_folder": str(folder), "target_branches": {REPO: "main"}}))
    store.state.update(
        threads={"ORCH": {"id": "ORCH", "run": "idle", "cwd": str(folder)},
                 "T_OWN": {"id": "T_OWN", "cwd": str(folder), "status": "need", "run": "idle"}},
        messages=[])
    ownbranches.record("T_OWN", "git checkout -b feat/own-thread")

    for _ in range(5):                     # a look that gh could not answer (a busy machine) is repeated
        ciwatch.run_watch(force=True)
        if any(t.get("adoptedPr") for t in store.state["threads"].values()):
            break
    ciwatch.run_watch(force=True)          # another look must not change anything

    repairs = {t["adoptedPr"] for t in store.state["threads"].values() if t.get("adoptedPr")}
    # nobody but the stale, ownerless pull request got a repair thread of its own
    assert repairs == {f"{REPO}#{ABANDONED}"}, (repairs, store.state["ciWatch"].get("last"), store.state["ciWatch"].get("prNext"))
    # the pull request of this board's own thread stays with that thread: tracked for its recovery, no thread made for it
    from board.db import SqliteBoardStore
    with SqliteBoardStore.recovery_database(config.DATA) as db:
        tracked = {(r["pr"], r["tid"]) for r in db.execute("SELECT pr, tid FROM prs").fetchall()}
    assert tracked == {(OWN, "T_OWN")}, tracked
    # the only messages are the ones of the repair thread of the abandoned pull request
    repair_tids = {tid for tid, t in store.state["threads"].items() if t.get("adoptedPr")}
    assert len(repair_tids) == 1 and {m["thread"] for m in store.state["messages"]} == repair_tids
    # the board says why it left the others alone, once each
    held = [json.loads(line) for line in (config.DATA / "decisions.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    skipped = {d["reason"].split(":")[0]: d["reason"] for d in held if d.get("decision") == "pr-repair-skipped"}
    assert set(skipped) == {f"{REPO}#{n}" for n in (FOREIGN, MERGED, CLOSED)}, skipped
    assert "another board" in skipped[f"{REPO}#{FOREIGN}"]
    assert "merged" in skipped[f"{REPO}#{MERGED}"] and "closed" in skipped[f"{REPO}#{CLOSED}"]
    assert len([d for d in held if d.get("decision") == "pr-repair-skipped"]) == 3


if __name__ == "__main__":
    if os.environ.get("OWNERSHIP_SCENARIO"):
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
        from tests.claim_github import install
        install()
        _run_scenario()

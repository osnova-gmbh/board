"""The metrics feedback loop (board/metrics_feedback.py) on real data folders: release boundaries recorded on main (and
only there), backfilled from a real git history; a master's federated metrics over three boards (one read over a real
signed /remote/v1/metrics request) with the weighted sums checked exactly; the post-release evaluation on a real
board.db + decision log + run ledger + quality ledger with planted offending threads; Super's feed; the routes over
real HTTP; and the evaluation thread started for real (its run is recorded, not launched)."""
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-metrics-feedback-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]

from board import agents, app, config, db, federation_http, metrics_feedback as mf, runs, selfupdate, store, super_agent, web
from board.federation_crypto import FederationKeyStore, generate_keypair
from board.federation_transport import DirectHttpsTransport, PeerTarget

assert config.DATA == TMP, "tests must never touch the real data folder"

sys.path.insert(0, str(HERE / "tests"))
import real_post

_post = real_post.poster(web)

DAY = 86400
BASE = float(int(time.time()) - 12 * DAY)          # merges older than a day: their cost cohort is mature
P0, P1, P2 = BASE, BASE + 3 * DAY, BASE + 6 * DAY
MODEL = "claude-sonnet-4-5"


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class Board:
    """A board data folder written the way the board writes it: decisions.jsonl, usage.jsonl, quality.jsonl and
    (optionally) a real board.db holding the threads and permission cards."""

    def __init__(self, folder):
        self.folder = pathlib.Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.decisions, self.usage, self.quality = [], [], []
        self.threads, self.perms = {}, []

    def thread(self, tid, title, repo="acme/app"):
        self.threads[tid] = {"id": tid, "uuid": str(uuid.uuid4()), "title": title, "status": "open", "repo": repo,
                             "engine": "claude", "model": MODEL}

    def run(self, rid, tid, at, turns, inp, out, usd, cw=0, outcome="done", error="", repo="acme/app", kind="work"):
        self.usage.append({"ev": "start", "run": rid, "thread": tid, "at": at, "engine": "claude", "model": MODEL,
                           "effort": "high", "where": "local", "repo": repo, "kind": kind})
        end = {"ev": "end", "run": rid, "end": at + 1800, "outcome": outcome, "agentTurns": turns,
               "tokens": inp + cw + out, "use": {MODEL: {"in": inp, "cw": cw, "out": out, "cr": 0, "usd": usd}}}
        if error:
            end["error"] = error
        self.usage.append(end)

    def decide(self, at, tid, decision, **kw):
        self.decisions.append({"at": iso(at), "thread": tid, "decision": decision, **kw})

    def card(self, at, tid, command, decided=True, auto=False):
        self.perms.append({"id": f"p{len(self.perms)}", "thread": tid, "tool": "Bash", "input": {"command": command},
                           "at": iso(at), "state": "allowed", "auto": auto,
                           **({"decidedAt": iso(at + 60)} if decided else {})})

    def q(self, metric, event_id, at, **kw):
        self.quality.append({"schema": 2, "metric": metric, "eventId": event_id, "at": at, "source": "GitHub",
                             "observedAt": at, "eligible": True, **kw})

    def clean_merge(self, repo, pr, tid, at, usd):
        self.q("merge", f"{repo}#{pr}", at, repo=repo, pr=pr, thread=tid, allocationComplete=True, hotfixThrough=at + DAY + 60)
        self.q("allocation", f"{repo}#{pr}:run:{tid}", at - 60, repo=repo, pr=pr, thread=tid, callId=f"run:{tid}-{pr}",
               weight=1.0, usd=usd, basis="api", priceSource="API-equivalent estimate", engine="claude")

    def write(self, with_db=True):
        for name, rows in (("decisions.jsonl", self.decisions), ("usage.jsonl", self.usage), ("quality.jsonl", self.quality)):
            with open(self.folder / name, "a", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")
        if with_db:
            db.SqliteBoardStore(self.folder / "board.db").write_state(
                {"threads": self.threads, "permissions": self.perms, "messages": []})
        return self.folder


def planted_board(folder):
    """Board 1. Prior period: two quiet threads. Current period: T20 asks the owner six times for the same `git push`
    and twice the same question; T21 burns $30 mostly on cache writes; T22 and T23 fail the same pytest in the same
    repository, T22's review finds two must-fix items and its PR's first push is red."""
    b = Board(folder)
    for tid, title in (("T10", "Add staging URL"), ("T11", "Docs for sync"), ("T20", "Fix deploy script"),
                       ("T21", "Refactor usage ledger"), ("T22", "Sync worker retries"), ("T23", "Sync worker backoff")):
        b.thread(tid, title)
    # prior [P0, P1)
    b.run("r10", "T10", P0 + 3600, 10, 1000, 500, 1.0)
    b.run("r11", "T11", P0 + 7200, 10, 1000, 500, 1.0)
    b.decide(P0 + 3 * 3600, "T10", "ask-user", source="engine", reason="need the staging URL", inputs={"run": "r10"})
    b.decide(P0 + 4 * 3600, "T11", "complete", source="engine", inputs={"run": "r11"})
    for i in range(4):
        b.decide(P0 + 5 * 3600 + i, "ORCH", "reply", source="orchestrator")
    b.decide(P0 + 6 * 3600, "T10", "review-result", **{"from": "R10", "must_count": 0, "should_count": 0})
    b.q("firstPassGreenRate", "acme/app#5", P0 + 5 * 3600, repo="acme/app", pr=5, thread="T11", numerator=1, denominator=1,
        status="complete")
    # current [P1, P2)
    b.run("r20", "T20", P1 + 3600, 12, 2000, 1000, 1.5)
    b.run("r20b", "T20", P1 + 5 * 3600, 8, 1000, 500, 0.5)
    for i in range(6):
        b.card(P1 + 2 * 3600 + i * 600, "T20", "git push origin main")
    b.decide(P1 + 3 * 3600, "T20", "ask-user", source="engine", reason="which branch should I push to?", inputs={"run": "r20"})
    b.decide(P1 + 6 * 3600, "T20", "ask-user", source="engine", reason="which branch should I push to?", inputs={"run": "r20b"})
    b.run("r21", "T21", P1 + 7200, 60, 5000, 20000, 30.0, cw=200000)
    b.decide(P1 + 30 * 3600, "T21", "complete", source="engine", inputs={"run": "r21"})
    b.run("r22", "T22", P1 + 4 * 3600, 15, 2000, 1000, 2.0, outcome="failed", error="pytest: test_sync_retry timed out")
    b.run("r23", "T23", P1 + 8 * 3600, 10, 1000, 500, 1.0, outcome="failed", error="pytest: test_sync_retry timed out")
    b.decide(P1 + 9 * 3600, "T22", "review-result", **{"from": "R22", "must_count": 2, "should_count": 1})
    b.decide(P1 + 10 * 3600, "ORCH", "reply", source="orchestrator")
    b.q("firstPassGreenRate", "acme/app#7", P1 + 5 * 3600, repo="acme/app", pr=7, thread="T22", numerator=0, denominator=1,
        status="complete")
    return b.write()


def board_two(folder):
    b = Board(folder)
    for i, turns in ((1, 10), (2, 20), (3, 30)):
        b.thread(f"A{i}", f"Task A{i}")
        b.run(f"a{i}", f"A{i}", P0 + i * 3600, turns, 1000, 500, 1.0)
    b.decide(P0 + 5 * 3600, "A1", "ask-user", source="engine", inputs={"run": "a1"})
    b.decide(P0 + 6 * 3600, "A1", "complete", source="engine", inputs={"run": "a1"})
    b.decide(P0 + 7 * 3600, "A2", "ask-user", source="engine", inputs={"run": "a2"})
    b.decide(P0 + 8 * 3600, "A2", "hold", source="supervisor:relay")
    for i, green in enumerate((1, 1, 0, 0)):
        b.q("firstPassGreenRate", f"acme/svc#{i + 1}", P0 + DAY + i, repo="acme/svc", pr=i + 1, numerator=green, denominator=1,
            status="complete")
    b.clean_merge("acme/svc", 1, "A1", P0 + 2 * DAY, 4.0)
    b.clean_merge("acme/svc", 2, "A2", P0 + 2 * DAY + 60, 6.0)
    return b.write()


def board_three(folder):
    b = Board(folder)
    b.thread("B1", "Task B1")
    b.run("b1", "B1", P0 + 3600, 4, 600, 400, 1.0)
    b.decide(P0 + 2 * 3600, "ORCH", "reply", source="orchestrator")
    b.decide(P0 + 3 * 3600, "ORCH", "reply", source="orchestrator")
    b.card(P0 + 4 * 3600, "B1", "rm -rf build")
    b.q("firstPassGreenRate", "acme/web#1", P0 + DAY, repo="acme/web", pr=1, numerator=1, denominator=1, status="complete")
    b.clean_merge("acme/web", 1, "B1", P0 + 2 * DAY, 8.0)
    return b.write()


def tree_state(folder):
    """Every file under the folder with its size and content hash: what "nothing was written" is checked against."""
    out = {}
    for p in sorted(pathlib.Path(folder).rglob("*")):
        if p.is_file():
            out[str(p.relative_to(folder))] = (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
    return out


def git(repo, *args, env=None):
    return subprocess.run(["git", *config.GIT_SAFE, "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", **(env or {})}).stdout.strip()


def make_repo(folder, subjects, start=BASE):
    repo = pathlib.Path(folder)
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    for i, s in enumerate(subjects):
        (repo / f"f{i}.txt").write_text(s, encoding="utf-8")
        git(repo, "add", "-A")
        stamp = f"@{int(start + i * 3 * DAY)} +0000"
        git(repo, "commit", "-q", "-m", s, env={"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})
    return repo


class ReleaseBoundaries(unittest.TestCase):
    def setUp(self):
        self.folder = pathlib.Path(tempfile.mkdtemp(prefix="mf-bounds-", dir=TMP))

    def test_a_release_on_main_is_recorded_once_and_another_branch_is_skipped(self):
        row = mf.record_release_boundary(self.folder, branch="main", old_commit="a" * 40, new_commit="b" * 40, event="applied",
                                         ts=P1, subject="feat: x (#1234)", pr_number=1234)
        self.assertEqual((row["new_commit"], row["event"], row["pr_number"]), ("b" * 40, "applied", 1234))
        self.assertIsNone(mf.record_release_boundary(self.folder, branch="main", old_commit="a" * 40, new_commit="b" * 40,
                                                     event="applied", ts=P1 + 5))
        self.assertIsNotNone(mf.record_release_boundary(self.folder, branch="main", old_commit="a" * 40, new_commit="b" * 40,
                                                        event="restart", ts=P1 + 10))
        self.assertIsNone(mf.record_release_boundary(self.folder, branch="staging", old_commit="b" * 40, new_commit="c" * 40,
                                                     event="applied", ts=P2))
        self.assertIsNotNone(mf.record_release_boundary(self.folder, branch="staging", old_commit="b" * 40, new_commit="d" * 40,
                                                        event="applied", ts=P2, force=True))
        rows = mf.load_release_boundaries(self.folder)
        self.assertEqual([(r["new_commit"][0], r["event"]) for r in rows], [("b", "applied"), ("b", "restart"), ("d", "applied")])
        lines = (self.folder / mf.BOUNDARIES_FILE).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual([p["commit"][0] for p in mf.release_points(rows)], ["b", "d"])

    def test_concurrent_records_of_one_release_write_one_line(self):
        import threading
        barrier = threading.Barrier(8)

        def go():
            barrier.wait()
            mf.record_release_boundary(self.folder, branch="main", old_commit="", new_commit="e" * 40, event="restart", ts=P1)
        workers = [threading.Thread(target=go) for _ in range(8)]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
        self.assertEqual(len((self.folder / mf.BOUNDARIES_FILE).read_text(encoding="utf-8").splitlines()), 1)

    def test_history_sync_reads_git_generations_and_updates_and_read_only_writes_nothing(self):
        repo = make_repo(self.folder / "repo", ["init", "feat: boundaries (#101)", "Merge pull request #102 from x/y", "fix: z (#103)"])
        shas = git(repo, "log", "--first-parent", "--format=%H", "main").split()[::-1]
        data = self.folder / "data"
        data.mkdir()
        with open(data / "generations.jsonl", "w", encoding="utf-8") as f:
            for i, sha in enumerate(shas[:3]):
                f.write(json.dumps({"gen": f"g{i}", "commit": sha, "at": BASE + i * 3 * DAY + 600}) + "\n")
            f.write(json.dumps({"gen": "gx", "commit": "f" * 40, "at": BASE + 9 * DAY + 900}) + "\n")   # not on main
        with open(data / "updates.jsonl", "w", encoding="utf-8") as f:
            f.write(json.dumps({"event": "applied", "ts": BASE + 9 * DAY + 60, "old": shas[2], "new": shas[3]}) + "\n")
            f.write(json.dumps({"event": "canary-failed", "ts": BASE + 9 * DAY, "new": shas[3]}) + "\n")
        before = tree_state(data)
        rows = mf.sync_release_boundaries_from_history(data, repo_dir=repo, write=False)
        self.assertEqual(tree_state(data), before, "write=False must not touch the data folder")
        merges = [r for r in rows if r["event"] == "main-merge"]
        self.assertEqual([r["pr_number"] for r in merges], [None, 101, 102, 103])
        self.assertEqual({r["event"] for r in rows}, {"main-merge", "generation-commit", "update-applied"})
        self.assertNotIn("f" * 40, {r["new_commit"] for r in rows})
        self.assertEqual([p["commit"] for p in mf.release_points(rows)], shas)
        written = mf.sync_release_boundaries_from_history(data, repo_dir=repo, write=True)
        self.assertEqual(len(written), len(rows))
        self.assertEqual(len(mf.load_release_boundaries(data)), len(rows))
        self.assertEqual(len(mf.sync_release_boundaries_from_history(data, repo_dir=repo, write=True)), len(rows))   # idempotent

    def test_selfupdate_and_startup_record_the_release_on_main_only(self):
        repo = make_repo(self.folder / "repo", ["init", "feat: metrics loop (#1600)"])
        old, new = git(repo, "rev-parse", "HEAD~1"), git(repo, "rev-parse", "HEAD")
        data = self.folder / "data"
        data.mkdir()
        saved = selfupdate.REPO, selfupdate.LOG, selfupdate.START
        self.addCleanup(lambda: (setattr(selfupdate, "REPO", saved[0]), setattr(selfupdate, "LOG", saved[1]),
                                 setattr(selfupdate, "START", saved[2])))
        selfupdate.REPO, selfupdate.LOG, selfupdate.START = repo, data / "updates.jsonl", ""
        selfupdate._record_boundary(old, new, "applied", P1, "feature/x")
        self.assertEqual(mf.load_release_boundaries(data), [])
        selfupdate._record_boundary(old, new, "applied", P1, "main")
        rows = mf.load_release_boundaries(data)
        self.assertEqual([(r["event"], r["pr_number"], r["subject"]) for r in rows], [("applied", 1600, "feat: metrics loop (#1600)")])
        self.assertIsNone(app.record_startup_release(data), "the running commit is already recorded")
        (repo / "g.txt").write_text("x", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "fix: next (#1601)")
        row = app.record_startup_release(data)
        self.assertEqual((row["event"], row["old_commit"], row["pr_number"]), ("startup-new-release", new, 1601))
        git(repo, "checkout", "-q", "-b", "side")
        (repo / "h.txt").write_text("y", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "side work")
        self.assertIsNone(app.record_startup_release(data), "a start off main is no release")


class FederatedMetrics(unittest.TestCase):
    def test_three_boards_aggregate_by_weighted_sums_and_an_unreachable_peer_is_named(self):
        root = pathlib.Path(tempfile.mkdtemp(prefix="mf-fed-", dir=TMP))
        one, two, three = planted_board(root / "board-1"), board_two(root / "board-2"), board_three(root / "board-3")
        kid, priv, pub = generate_keypair(issuer="master")
        repo = db.SqliteBoardStore(root / "board-2-remote.db")
        keys = FederationKeyStore(repo)
        keys.register(kid, "master", pub, role="master")
        srv = federation_http.start_server(
            "127.0.0.1", 0, board_id="board-2", repository=repo, key_store=keys, enforce_start_time=False,
            metrics_provider=lambda lo, hi: mf.local_metrics(two, lo, hi, "board-2"))
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        transport = DirectHttpsTransport()
        target = PeerTarget(board_id="board-2", url=f"http://127.0.0.1:{srv.server_address[1]}", key_id=kid,
                            private_key_b64=priv, allow_insecure_http=True)
        dead = PeerTarget(board_id="board-4", url="http://127.0.0.1:9", key_id=kid, private_key_b64=priv,
                          allow_insecure_http=True, timeout_s=1.0)
        collectors = [mf.LocalMetricsCollector(one, "board-1"), mf.RemotePeerMetricsCollector(target, transport),
                      mf.LocalMetricsCollector(three, "board-3"), mf.RemotePeerMetricsCollector(dead, transport)]
        got = mf.aggregate_federated_metrics(collectors, P0, P0 + 7 * DAY)
        self.assertEqual([b["board_id"] for b in got["boards"]], ["board-1", "board-2", "board-3"])
        self.assertEqual([u["board_id"] for u in got["unreachable"]], ["board-4"])
        per = {b["board_id"]: b["counts"] for b in got["boards"]}
        self.assertEqual({k: (c["work_decisions"], c["work_threads"]) for k, c in per.items()},
                         {"board-1": (9, 6), "board-2": (2, 3), "board-3": (1, 1)})
        k = got["kpis"]
        self.assertEqual(k["decisionsPerThread"], round(12 / 10, 4))          # not (9/6 + 2/3 + 1/1) / 3
        self.assertEqual(k["firstPassGreenRate"], round(4 / 7, 4))
        self.assertEqual(k["costPerCleanMergedPR"], round(18 / 3, 4))          # not (10/2 + 8/1) / 2
        self.assertEqual(k["turnsPerThread"], round(189 / 10, 2))
        self.assertEqual(k["tokensPerThread"], round(242500 / 10, 1))
        avh = got["automatedVsHuman"]
        self.assertEqual(avh["by"], {"engine": 8, "orchestrator": 7, "supervisor": 1, "owner": 7})
        self.assertEqual((avh["automated"], avh["human"]), (16, 7))
        self.assertEqual((avh["automatedSharePct"], avh["humanSharePct"]), (round(1600 / 23, 2), round(700 / 23, 2)))
        self.assertEqual(got["speed"]["threadsPerDay"], round(10 / 7, 3))
        self.assertEqual(set(got["speed"]["perBoardMedianCycleSeconds"]), {"board-1", "board-2", "board-3"})

    def test_remote_metrics_route_answers_a_signed_request_and_refuses_a_bad_window(self):
        root = pathlib.Path(tempfile.mkdtemp(prefix="mf-route-", dir=TMP))
        three = board_three(root / "board-3")
        kid, priv, pub = generate_keypair(issuer="master")
        repo = db.SqliteBoardStore(root / "remote.db")
        keys = FederationKeyStore(repo)
        keys.register(kid, "master", pub, role="master")
        srv = federation_http.start_server(
            "127.0.0.1", 0, board_id="board-3", repository=repo, key_store=keys, enforce_start_time=False,
            metrics_provider=lambda lo, hi: mf.local_metrics(three, lo, hi, "board-3"))
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        target = PeerTarget(board_id="board-3", url=f"http://127.0.0.1:{srv.server_address[1]}", key_id=kid,
                            private_key_b64=priv, allow_insecure_http=True)
        data = DirectHttpsTransport().fetch_metrics(target, P0, P0 + 7 * DAY)
        self.assertEqual((data["board_id"], data["counts"]["work_threads"], data["counts"]["clean_merged_prs"]), ("board-3", 1, 1))
        self.assertEqual(data["kpis"]["costPerCleanMergedPR"], 8.0)
        status, body = DirectHttpsTransport()._signed_request(target, "GET", f"/remote/v1/metrics?from={int(P1)}&to={int(P0)}")
        self.assertEqual(status, 400, body)
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        conn.request("GET", "/remote/v1/metrics?days=7")
        self.assertEqual(conn.getresponse().status, 401)                       # unsigned: refused
        conn.close()

    def test_a_metrics_answer_for_another_period_is_refused(self):
        import http.server
        import json as _json
        import threading as _threading
        stale = {"board_id": "board-3", "from": int(P0) - 7 * DAY, "to": int(P0), "counts": {}, "kpis": {}}

        class Replay(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                raw = _json.dumps(stale).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Replay)
        _threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        kid, priv, _ = generate_keypair(issuer="master")
        target = PeerTarget(board_id="board-3", url=f"http://127.0.0.1:{srv.server_address[1]}", key_id=kid,
                            private_key_b64=priv, allow_insecure_http=True)
        from board.federation_transport import TransportError
        with self.assertRaisesRegex(TransportError, "window mismatch"):
            DirectHttpsTransport().fetch_metrics(target, P0, P0 + 7 * DAY)
        stale.update({"from": int(P0), "to": int(P0 + 7 * DAY)})               # the period asked for: taken
        self.assertEqual(DirectHttpsTransport().fetch_metrics(target, P0, P0 + 7 * DAY)["board_id"], "board-3")


class ReleaseEvaluation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = pathlib.Path(tempfile.mkdtemp(prefix="mf-eval-", dir=TMP))
        cls.data = planted_board(cls.root / "board-1")
        for sha, at in (("1" * 40, P0), ("2" * 40, P1), ("3" * 40, P2)):
            mf.record_release_boundary(cls.data, branch="main", old_commit="", new_commit=sha, event="restart", ts=at)
        before = tree_state(cls.data)
        cls.report = mf.analyze_release_period(cls.data)
        cls.unchanged = tree_state(cls.data) == before

    def test_the_analysis_writes_nothing_and_picks_the_last_two_inter_merge_periods(self):
        self.assertTrue(self.unchanged, "analyze_release_period must not write into the data folder")
        p = self.report["periods"]
        self.assertEqual((p["prior"]["from"], p["prior"]["to"], p["current"]["from"], p["current"]["to"]), (P0, P1, P1, P2))
        self.assertEqual([b["commit"][0] for b in self.report["boundaries"]], ["1", "2", "3"])
        self.assertEqual(self.report["source"], "board.db")
        self.assertEqual(self.report["scan"]["permission_cards"], 6)

    def test_kpi_deltas_are_exact(self):
        k = self.report["kpis"]
        self.assertEqual((k["decisionsPerThread"]["prior"], k["decisionsPerThread"]["current"]), (0.5, 2.0))
        self.assertEqual((k["decisionsPerThread"]["delta_pct"], k["decisionsPerThread"]["verdict"]), (300.0, "worse"))
        self.assertEqual(k["decisionsBy"]["owner"], {"current": 6, "prior": 0, "delta": 6})        # the six cards the owner decided
        self.assertEqual((k["firstPassGreenRate"]["prior"], k["firstPassGreenRate"]["current"], k["firstPassGreenRate"]["verdict"]),
                         (1.0, 0.0, "worse"))
        self.assertEqual((k["spendPerThread"]["current"], k["spendPerThread"]["verdict"]), (8.75, "worse"))
        self.assertEqual((k["turnsPerThread"]["prior"], k["turnsPerThread"]["current"]), (10.0, 26.25))
        self.assertEqual(k["tokensPerThread"]["current"], 58500.0)
        self.assertEqual((k["reworkShare"]["current"], k["reworkShare"]["verdict"]), (0.25, "worse"))
        self.assertEqual((k["reviewMustFixCatchRate"]["prior"], k["reviewMustFixCatchRate"]["current"]), (0.0, 1.0))
        self.assertEqual((k["automatedSharePct"]["prior"], k["automatedSharePct"]["current"], k["automatedSharePct"]["verdict"]),
                         (100.0, 40.0, "worse"))
        self.assertEqual((k["humanSharePct"]["current"], k["humanSharePct"]["verdict"]), (60.0, "worse"))
        self.assertEqual(k["threadsPerDay"]["verdict"], "better")
        self.assertEqual(k["costPerCleanMergedPR"]["verdict"], "flat")

    def test_root_causes_cite_the_planted_threads_rules_and_failure_signatures(self):
        causes = {c["kpi"]: c for c in self.report["root_causes"]}
        dec = causes["decisionsPerThread"]
        self.assertEqual(dec["threads"][0], "T20")
        text = " ".join(dec["evidence"])
        self.assertIn("T20 'Fix deploy script'", text)
        self.assertIn("Bash: git push x6", text)
        self.assertIn("which branch should I push to? x2", text)
        self.assertIn("owner +6", text)
        spend = causes["spendPerThread"]
        self.assertEqual(spend["threads"][0], "T21")
        self.assertIn("200000 cache writes", " ".join(spend["evidence"]))
        self.assertEqual(causes["turnsPerThread"]["threads"][0], "T21")
        fpg = " ".join(causes["firstPassGreenRate"]["evidence"])
        self.assertIn("run failed: pytest: test_sync_retry timed out in acme/app: 2x across T22, T23", fpg)
        self.assertIn("review must-fix in acme/app: 2x across T22", fpg)
        shift = self.report["trace"]["automation_shift"]
        self.assertEqual(shift["by_source"]["owner"], {"current": 6, "prior": 0, "delta": 6})
        self.assertIn({"source": "owner", "kind": "card Bash: git push", "delta": 6, "current": 6, "prior": 0}, shift["moved_kinds"])
        drivers = self.report["trace"]["decision_drivers"]
        self.assertEqual((drivers[0]["thread_id"], drivers[0]["decisions"], drivers[0]["by_reason"]), ("T20", 8, {"owner": 6, "escalation": 2}))
        self.assertEqual(drivers[0]["repo"], "acme/app")
        cost = self.report["trace"]["cost_and_turn_drivers"]["by_spend_usd"][0]
        self.assertEqual((cost["thread_id"], cost["spend_usd"], cost["cache_write_tokens"]), ("T21", 30.0, 200000))

    def test_recommendations_are_ranked_and_actionable(self):
        recs = self.report["recommendations"]
        self.assertEqual(recs[0]["priority"], "P1")
        push = next(r for r in recs if "Bash: git push" in r["action"])
        self.assertEqual((push["priority"], push["kpi"], push["threads"]), ("P1", "decisionsPerThread", ["T20"]))
        compact = next(r for r in recs if r["kpi"] == "spendPerThread")
        self.assertIn("Compact or split T21", compact["action"])
        quality = next(r for r in recs if r["kpi"] == "firstPassGreenRate")
        self.assertEqual(quality["priority"], "P1")
        self.assertIn("acme/app", quality["action"])
        self.assertEqual(recs, sorted(recs, key=lambda r: r["priority"]))
        prompt = self.report["eval_prompt"]
        self.assertIn("read-only", prompt)
        self.assertIn('"T20"', prompt)
        self.assertIn("<<UNTRUSTED", prompt)

    def test_explicit_window_and_markdown(self):
        again = mf.analyze_release_period(self.data, prior_lo=P0, prior_hi=P1, cur_lo=P1, cur_hi=P2)
        self.assertEqual(again["kpis"]["decisionsPerThread"], self.report["kpis"]["decisionsPerThread"])
        self.assertEqual(again["fingerprint"], self.report["fingerprint"])
        md = mf.render_markdown(again)
        self.assertIn("| decisionsPerThread | 0.5 | 2 | 300 | worse |", md)
        with self.assertRaises(ValueError):
            mf.analyze_release_period(self.data, prior_lo=P1, prior_hi=P0, cur_lo=P1, cur_hi=P2)

    def test_the_cli_evaluates_read_only_and_writes_json_and_markdown(self):
        out, md = self.root / "cli" / "r.json", self.root / "cli" / "r.md"
        before = tree_state(self.data)
        p = subprocess.run([sys.executable, "-I", str(HERE / "scripts" / "metrics_feedback.py"), "evaluate", "--data", str(self.data),
                            "--read-only", "--out", str(out), "--md-out", str(md)], capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(tree_state(self.data), before)
        got = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(got["root_causes"][0]["kpi"] if got["root_causes"] else None, self.report["root_causes"][0]["kpi"])
        self.assertIn("T20", md.read_text(encoding="utf-8"))


class PostReleaseTrigger(unittest.TestCase):
    def setUp(self):
        with store.lock:
            store.state["superAgent"] = {}
            store.state.setdefault("threads", {})
            store.state.setdefault("messages", [])
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="mf-trigger-", dir=TMP))
        self.data = planted_board(self.root / "board-1")
        for sha, at in (("1" * 40, P0), ("2" * 40, P1), ("3" * 40, P2)):
            mf.record_release_boundary(self.data, branch="main", old_commit="", new_commit=sha, event="restart", ts=at)

    def test_deterministic_mode_keeps_the_report_and_tells_super_once(self):
        report = mf.trigger_post_release_eval(self.data, out_dir=self.root / "out")
        self.assertTrue(report["super_new"])
        saved = json.loads(pathlib.Path(report["path"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["id"], report["id"])
        feed = super_agent.get_feed(limit=10)["feed"]
        item = next(i for i in feed if i["kind"] == "metrics_feedback")
        self.assertEqual(item["refs"]["report_id"], report["id"])
        self.assertIn("decisionsPerThread", item["message"])
        self.assertTrue(any("T20" in r["threads"] for r in item["refs"]["recommendations"]))
        again = mf.trigger_post_release_eval(self.data, out_dir=self.root / "out")
        self.assertFalse(again["super_new"], "the same evaluation is surfaced once")
        self.assertEqual(sum(1 for i in super_agent.get_feed(limit=50)["feed"] if i["kind"] == "metrics_feedback"), 1)
        logged = [json.loads(line) for line in (TMP / "decisions.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(d.get("decision") == "super-metrics-feedback" and d.get("report") == report["id"] for d in logged))

    def test_agent_mode_starts_a_read_only_medium_research_thread(self):
        started = []
        for mod, name, fake in ((runs, "start_run", lambda tid, msg: started.append((tid, msg))),
                                (agents, "engine_missing", lambda e: ""), (agents, "threads_engine", lambda: "claude")):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, fake)
        report = mf.trigger_post_release_eval(self.data, mode="agent", persist=False, notify_super=False, repo_dir=self.root)
        tid = report["eval_thread"]
        t = store.state["threads"][tid]
        self.assertEqual((t.get("research"), t.get("size")), (True, "medium"))
        self.assertTrue(t["title"].startswith("Metrics evaluation: release"))
        first = next(m for m in store.state["messages"] if m.get("thread") == tid)["text"]
        self.assertIn("Metrics Evaluation Agent (read-only research)", first)
        self.assertIn('"T20"', first)
        self.assertEqual([s[0] for s in started], [tid])

    def test_the_automatic_trigger_is_off_unless_the_setting_says_so(self):
        seen = []
        runner = lambda data, **kw: seen.append((data, kw)) or {"id": "x"}
        self.assertIsNone(mf.maybe_trigger_on_release(self.data, boundary={"new_commit": "3" * 40}, runner=runner, background=False))
        self.assertFalse(mf.auto_eval_enabled())
        got = mf.maybe_trigger_on_release(self.data, boundary={"new_commit": "3" * 40}, runner=runner, background=False, enabled=True)
        self.assertEqual((got["started"], got["mode"]), (True, "deterministic"))
        self.assertEqual(seen[0][0], self.data)


class Routes(unittest.TestCase):
    """The routes over real HTTP, on the test board's own data folder."""

    @classmethod
    def setUpClass(cls):
        b = Board(TMP)
        b.run("q20", "T20", P1 + 3600, 12, 2000, 1000, 1.5)
        b.run("q10", "T10", P0 + 3600, 10, 1000, 500, 1.0)
        b.decide(P0 + 2 * 3600, "T10", "ask-user", source="engine", inputs={"run": "q10"})
        for i in range(3):
            b.decide(P1 + 2 * 3600 + i, "T20", "ask-user", source="engine", reason="same question", inputs={"run": f"q20-{i}"})
        b.write(with_db=False)
        for sha, at in (("7" * 40, P0), ("8" * 40, P1), ("9" * 40, P2)):
            mf.record_release_boundary(TMP, branch="main", old_commit="", new_commit=sha, event="restart", ts=at)

    def setUp(self):
        with store.lock:
            store.state["superAgent"] = {}

    def test_reads_are_open_to_agents_and_the_evaluation_is_the_orchestrators(self):
        code, got, _ = _post.request("/api/metrics/feedback/boundaries", cookie=False)
        self.assertEqual(code, 200, got)
        self.assertEqual([p["commit"][0] for p in got["points"]], ["7", "8", "9"])
        code, got, _ = _post.request(f"/api/metrics/feedback/report?fresh=1&from={int(P0)}&mid={int(P1)}&to={int(P2)}", cookie=False)
        self.assertEqual(code, 200, got)
        self.assertEqual((got["kpis"]["decisionsPerThread"]["prior"], got["kpis"]["decisionsPerThread"]["current"]), (1.0, 3.0))
        self.assertEqual(got["trace"]["decision_drivers"][0]["thread_id"], "T20")
        code, got, _ = _post.request(f"/api/metrics/feedback/federated?from={int(P0)}&to={int(P2)}", cookie=False)
        self.assertEqual(code, 200, got)
        self.assertEqual((got["reachable"], got["unreachable"], got["counts"]["work_threads"]), (1, [], 2))
        code, got = _post("/api/metrics/feedback/evaluate", {"mode": "deterministic"}, agent="T20")
        self.assertEqual(code, 403, got)
        code, got = _post("/api/metrics/feedback/evaluate", {"mode": "deterministic"}, agent="ORCH")
        self.assertEqual(code, 200, got)
        self.assertTrue(got["super_new"])
        self.assertEqual(got["root_causes"][0]["kpi"], "decisionsPerThread")
        code, latest, _ = _post.request("/api/metrics/feedback/report", cookie=False)
        self.assertEqual((code, latest["id"]), (200, got["id"]))
        code, bad = _post("/api/metrics/feedback/evaluate", {"mode": "nonsense"})
        self.assertEqual(code, 400, bad)

    def test_the_routes_are_registered_together(self):
        from board import policy
        for route in ("/api/metrics/feedback/boundaries", "/api/metrics/feedback/report", "/api/metrics/feedback/federated"):
            self.assertIn(route, web.AGENT_READS)
        self.assertIn("/api/metrics/feedback/evaluate", web.AGENT_PATHS)
        self.assertIn("/api/metrics/feedback/evaluate", web.RELAY_ACTIONS)
        url = f"http://127.0.0.1:{config.PORT}"
        for route in ("boundaries", "report", "federated", "evaluate"):
            self.assertEqual(policy.board_own(f"curl -s {url}/api/metrics/feedback/{route}"), [], route)


if __name__ == "__main__":
    unittest.main()


class OwnerBurden(unittest.TestCase):
    """The morning report's and the federation's "decisions reaching you": the owner's own actions plus what still waits
    for them. Autonomous completions, parks and pauses are automated and never counted."""

    def test_autonomous_completions_and_parks_are_zero(self):
        ds = [{"thread": f"T{i}", "decision": "complete", "_at": 100.0 + i} for i in range(100)]
        ds += [{"thread": f"P{i}", "decision": "park", "park_on": "you", "_at": 100.0 + i} for i in range(20)]
        ds += [{"thread": f"Q{i}", "decision": "pause", "_at": 100.0 + i} for i in range(5)]
        perms = [{"thread": "T1", "auto": True, "by": "policy", "_at": 100.0}]
        self.assertEqual(mf._owner_burden(ds, perms), ([], 125))

    def test_asks_clicks_and_cards_count_once(self):
        ds = [{"thread": "T1", "decision": "ask-user", "_at": 100.0, "inputs": {"run": "r1"}},       # answered below
              {"thread": "T1", "decision": "continue", "source": "user", "_at": 200.0},              # the owner's answer
              {"thread": "T1", "decision": "ask-user", "_at": 300.0, "inputs": {"run": "r2"}},       # still waiting
              {"thread": "T1", "decision": "relayed", "source": "user", "_at": 310.0}]               # the same act as another line
        perms = [{"thread": "T1", "auto": False, "state": "allowed", "decidedAt": "1970-01-01T00:03:20Z"},
                 {"thread": "T1", "auto": False, "state": "waiting"},
                 {"thread": "T2", "auto": True, "by": "no answer"},
                 {"thread": "T2", "auto": True, "by": "policy"}]
        events, automated = mf._owner_burden(ds, perms)
        self.assertEqual(sorted((t, why) for t, why, _ in events),
                         [("T1", "escalation"), ("T1", "escalation"), ("T1", "owner"), ("T1", "owner"), ("T2", "escalation")])
        self.assertEqual(automated, 0)

    def test_items_super_raised_to_the_owner_are_escalations(self):
        ds = [{"thread": "T1", "decision": "super-escalation", "source": "super", "_at": 100.0},
              {"thread": "T2", "decision": "super-escalation", "source": "super", "_at": 100.0},
              {"thread": "T2", "decision": "continue", "source": "user", "_at": 200.0},                # answered on T2
              {"thread": "BOARD", "decision": "super-inbox", "escalated": True, "_at": 100.0},
              {"thread": "BOARD", "decision": "super-inbox", "escalated": False, "_at": 100.0}]       # only counted noise
        events, automated = mf._owner_burden(ds, [])
        self.assertEqual(sorted((t, why) for t, why, _ in events),
                         [("BOARD", "escalation"), ("T1", "escalation"), ("T2", "owner")])
        self.assertEqual(automated, 0)

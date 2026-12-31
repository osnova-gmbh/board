"""Lifecycle recording on the board's own merge, close and reopen paths, checked against real SQLite rows,
the real HTTP handler and the offline report script.
Run:  python -I tests/test_lifecycle_recording.py
"""
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-lifecycle-recording-test-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, intake, measurements, runs, status, store, web
from board.db import SqliteBoardStore
assert config.DATA == TMP, "tests must never touch the real data folder"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import real_post

REPO = "workspace/project"
BASE = 1_767_225_600


def iso(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def folder(name):
    path = TMP / name
    path.mkdir()
    return path


class PullRequestEvidence(unittest.TestCase):
    def test_board_merge_without_revision_time_is_recorded(self):
        t = {"id": "T1", "firstStartedAt": BASE}
        # The PR sweep first sees the PR in a list that carries updatedAt ...
        status.bind_pr(t, REPO, 7, verified=True, state="OPEN",
                       pr_times={"createdAt": iso(BASE + 60), "updatedAt": iso(BASE + 120)})
        # ... then lands it with a view that carries no revision time.
        status.bind_pr(t, REPO, 7, verified=True, state="MERGED", merge_commit="a" * 40, pr_times={"headRefName": "b"})
        record = t["lifecyclePrs"][f"{REPO}#7"]
        self.assertEqual(record["state"], "MERGED")
        self.assertNotIn("mergedAt", record)          # no occurrence time was given: none is invented
        self.assertEqual(t["outcome"], "merged")
        status.close_lifecycle(t)
        self.assertEqual(t["outcome"], "merged")

        timed = {"id": "T2", "firstStartedAt": BASE}
        status.bind_pr(timed, REPO, 8, verified=True, state="OPEN",
                       pr_times={"createdAt": iso(BASE + 60), "updatedAt": iso(BASE + 120)})
        status.bind_pr(timed, REPO, 8, verified=True, state="MERGED", merged_at=iso(BASE + 600), pr_times={})
        self.assertEqual((timed["outcome"], timed["mergedAt"]), ("merged", BASE + 600))

    def test_closed_predecessor_never_displaces_the_live_binding(self):
        t = {"id": "T3", "firstStartedAt": BASE}
        status.bind_pr(t, REPO, 10, verified=True, state="CLOSED",
                       pr_times={"createdAt": iso(BASE + 60), "closedAt": iso(BASE + 90), "updatedAt": iso(BASE + 90)})
        status.bind_pr(t, REPO, 11, verified=True, state="OPEN", branch="work",
                       pr_times={"createdAt": iso(BASE + 120), "updatedAt": iso(BASE + 120)})
        live = dict(t["pr"])
        status.bind_pr(t, REPO, 10, verified=True, state="CLOSED",
                       pr_times={"createdAt": iso(BASE + 60), "closedAt": iso(BASE + 90), "updatedAt": iso(BASE + 90)})
        self.assertEqual((t["pr"]["number"], t["pr"]["state"], t["pr"]["branch"]), (11, "OPEN", "work"))
        self.assertEqual(t["pr"], live)
        self.assertEqual(t["lifecyclePrs"][f"{REPO}#10"]["closedAt"], BASE + 90)
        self.assertEqual((t["firstPrAt"], t["lastPrAt"], t["outcome"]), (BASE + 60, BASE + 120, "open"))

    def test_reopen_after_merge_starts_a_clean_episode(self):
        t = {"id": "T4", "firstStartedAt": BASE}
        status.bind_pr(t, REPO, 12, verified=True, state="MERGED", merged_at=iso(BASE + 300),
                       pr_times={"createdAt": iso(BASE + 60)})
        status.close_lifecycle(t, accepted=True)
        self.assertEqual(t["outcome"], "merged")
        t["episodeId"] = "E2"
        status.reopen_lifecycle(t)
        for field in ("closedAt", "acceptedAt", "rejectedAt", "mergedAt", "firstMergedAt", "firstPrAt", "lastPrAt"):
            self.assertNotIn(field, t)
        self.assertEqual(t["outcome"], "open")
        # Polling the first episode's merged PR again does not make the new episode merged.
        status.bind_pr(t, REPO, 12, verified=True, state="MERGED", merged_at=iso(BASE + 300))
        self.assertEqual(t["outcome"], "open")
        self.assertNotIn("mergedAt", t)
        status.close_lifecycle(t, rejected=True)
        self.assertEqual((t["outcome"], t["rejectedAt"]), ("rejected", t["closedAt"]))


def post(path, body, cookie=True, agent=""):
    return _post(path, body, cookie=cookie, agent=agent)


_post = real_post.poster(web)


class RequestOrigin(unittest.TestCase):
    def setUp(self):
        store.state.clear()
        store.state.update({"threads": {"ORCH": {"id": "ORCH", "title": "orchestrator", "status": "done", "driver": "board", "cwd": str(TMP)},
                                        "T01": {"id": "T01", "title": "work", "status": "need", "driver": "board", "cwd": str(TMP),
                                                "options": [], "needs": "", "grants": {}, "updated": store.now()}},
                            "messages": [], "permissions": []})
        store.procs.clear()
        self.addCleanup(setattr, runs, "start_run", runs.start_run)
        self.addCleanup(setattr, store, "save_and_push", store.save_and_push)
        runs.start_run = lambda tid, msg: None
        store.save_and_push = lambda *a, **k: None

    def test_typed_text_and_button_clicks_have_separate_channels(self):
        for via, channel in (("typed", "page-typed"), ("button", "page-button")):
            with self.subTest(via):
                code, out = post("/api/send", {"thread": "T01", "text": f"message by {via}", "via": via})
                self.assertEqual(code, 200, out)
                [msg] = [m for m in store.state["messages"] if m.get("text") == f"message by {via}"]
                self.assertEqual(msg["entryChannel"], channel)

    def test_intake_links_only_an_unambiguous_request(self):
        handler = web.H.__new__(web.H)
        handler._relayed, handler._authed, handler._lane, handler._requested_at = "", False, "intake", BASE + 900
        request = {"id": "req1", "thread": "ORCH", "at": iso(BASE), "principal": "user", "requestedAt": BASE}
        note = {"id": "note1", "thread": "ORCH", "at": iso(BASE + 30), "orch_kind": sorted(intake.BOARD_KINDS)[0]}
        second = {"id": "req2", "thread": "ORCH", "at": iso(BASE + 60), "principal": "user", "requestedAt": BASE + 60}
        store.state["messages"].extend([request, note, second])
        self.addCleanup(setattr, intake, "running", intake.running)
        intake.running = lambda: {"msgs": ["req1", "note1"]}
        linked = handler._thread_request(actor="orchestrator")
        self.assertEqual((linked["entryChannel"], linked["requestedAt"], linked["requestedBy"]), ("orch-intake", BASE, "user"))
        self.assertEqual((linked["requestMessageId"], linked["dispatchedBy"]), ("req1", "orchestrator"))
        self.assertEqual(linked["sourceMessageIds"], ["req1", "note1"])
        intake.running = lambda: {"msgs": ["req1", "note1", "req2"]}
        ambiguous = handler._thread_request(actor="orchestrator")
        self.assertEqual((ambiguous["requestedAt"], ambiguous["requestedBy"]), (None, "unreported"))
        self.assertNotIn("requestMessageId", ambiguous)
        intake.running = lambda: {"msgs": ["note1"]}
        board_only = handler._thread_request(actor="orchestrator")
        self.assertEqual((board_only["requestedAt"], board_only["requestedBy"]), (BASE + 900, "orchestrator"))


class StoredEpisodes(unittest.TestCase):
    def test_full_write_still_removes_dropped_top_level_keys(self):
        db = SqliteBoardStore(folder("sweep") / "board.db")
        thread = {"id": "T1", "uuid": "00000000-0000-4000-8000-000000000001", "status": "need", "closedAt": BASE, "outcome": "closed"}
        db.write_state({"threads": {"T1": thread}, "messages": [], "permissions": [], "ciWatch": {"x": 1}})
        db.write_state({"threads": {"T1": dict(thread, title="changed")}, "messages": [], "permissions": []})
        self.assertNotIn("ciWatch", SqliteBoardStore(db.path).read_state())

    def test_reopened_thread_counts_only_its_selected_episode_decisions(self):
        data = folder("episodes")
        db = SqliteBoardStore(data / "board.db")
        first = {"id": "T9", "uuid": "00000000-0000-4000-8000-000000000009", "kind": "work", "status": "done", "created": iso(BASE),
                 "closedAt": BASE + 600, "outcome": "closed",
                 "decisionPoints": {"a": {"source": "engine", "decision": "continue", "at": iso(BASE + 100), "episodeId": "T9"}}}
        db.write_state({"threads": {"T9": first}, "messages": [], "permissions": []})
        reopened = {k: v for k, v in first.items() if k not in ("closedAt",)}
        reopened.update(status="need", episodeId="E2", outcome="open", lifecycleReopenedAt=BASE + 1000)
        reopened["decisionPoints"] = dict(first["decisionPoints"],
                                          d={"source": "engine", "decision": "continue", "at": iso(BASE + 1100), "episodeId": "E2"})
        db.write_state({"threads": {"T9": reopened}, "messages": [], "permissions": []})
        ledger = [
            {"thread": "T9", "at": iso(BASE + 100), "source": "engine", "id": "a", "pointId": "a", "decision": "continue"},
            {"thread": "T9", "at": iso(BASE + 200), "source": "engine", "id": "x", "decision": "continue"},
            {"thread": "T9", "at": iso(BASE + 1100), "source": "engine", "id": "d", "pointId": "d", "decision": "continue"},
            {"thread": "T9", "at": iso(BASE + 1200), "source": "engine", "id": "y", "decision": "continue"},
        ]
        (data / "decisions-2026-01.jsonl").write_text("".join(json.dumps(r) + "\n" for r in ledger), encoding="utf-8")
        current = measurements.cycle_times(data, {"outcome": ["open"]})
        self.assertEqual((current["episodes"], current["outcomes"]), (1, {"open": 1}))
        self.assertEqual(current["decisionPoints"], {"engine": 2})       # d and y, never a or x
        earlier = measurements.cycle_times(data, {"outcome": ["closed"]})
        self.assertEqual((earlier["episodes"], earlier["outcomes"]), (1, {"closed": 1}))
        self.assertEqual(earlier["decisionPoints"], {"engine": 2})       # a and x
        both = measurements.cycle_times(data)
        self.assertEqual((both["episodes"], both["decisionPoints"]), (2, {"engine": 4}))

    def test_done_thread_without_recorded_end_is_closed_not_open(self):
        data = folder("closed-elsewhere")
        db = SqliteBoardStore(data / "board.db")
        thread = {"id": "T8", "uuid": "00000000-0000-4000-8000-000000000008", "kind": "work", "status": "done", "created": iso(BASE), "outcome": "open"}
        db.write_state({"threads": {"T8": thread}, "messages": [], "permissions": []})
        report = measurements.cycle_times(data)
        self.assertEqual(report["outcomes"], {"closed": 1})
        self.assertEqual(report["stages"]["endToEnd"]["n"], 0)

    def test_offline_report_reads_a_read_only_snapshot_without_side_files(self):
        data = folder("read-only-snapshot")
        db = SqliteBoardStore(data / "board.db")
        thread = {"id": "T7", "uuid": "00000000-0000-4000-8000-000000000007", "kind": "work", "status": "need", "created": iso(BASE),
                  "requestedAt": BASE, "receivedAt": BASE + 60, "outcome": "open"}
        db.write_state({"threads": {"T7": thread}, "messages": [], "permissions": []})
        for side in ("board.db-wal", "board.db-shm"):
            (data / side).unlink(missing_ok=True)
        expected = measurements.cycle_times(data)
        before = sorted(p.name for p in data.iterdir())
        data.chmod(stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(data.chmod, stat.S_IRWXU)
        env = {k: v for k, v in os.environ.items() if k != "BOARD_DATA"}
        output = subprocess.check_output([sys.executable, "-I", str(HERE / "scripts" / "cycle_time_report.py"),
                                          "--data", str(data)], env=env, timeout=60, text=True)
        self.assertEqual(json.loads(output), expected)
        self.assertEqual(sorted(p.name for p in data.iterdir()), before)


if __name__ == "__main__":
    unittest.main()

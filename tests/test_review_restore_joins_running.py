"""A review asked for a restored snapshot joins the reviewer that already runs for the thread and kind."""
import json
import os
import subprocess
import sys
import time

from http_board import ROOT, HTTPBoard


def _claim_key(data, cwd):
    """The claim key spawn_review computes for T5 in its folder, measured by the production code in a fresh process."""
    probe = data / "key-probe"
    probe.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(BOARD_DATA=str(probe), BOARD_SETTINGS=str(probe / "settings.json"))
    code = ("import json,sys; sys.path.insert(0, sys.argv[1]); from board import store, reviewgate, usage\n"
            "t = {'id': 'T5', 'title': 'the work', 'goal': 'g', 'status': 'need', 'run': 'idle', 'cwd': sys.argv[2]}\n"
            "store.state.update(threads={'T5': t}, messages=[], permissions=[])\n"
            "seen = reviewgate.snapshot('T5', t)\n"
            "repo = seen.get('repo') or usage.repo_of(sys.argv[2]).removeprefix('folder: ')\n"
            "print(json.dumps(json.dumps([repo, seen.get('work') or 'T5', seen['snapshot_digest'], 'quality'])))")
    out = subprocess.run([sys.executable, "-B", "-I", "-c", code, str(ROOT), cwd], env=env, capture_output=True,
                         text=True, encoding="utf-8", timeout=60, check=True)
    return json.loads(out.stdout)


class RestoredReviewHTTP(HTTPBoard):
    def prepare_seed(self, seed):
        cwd = str(self.data)
        key_a = _claim_key(self.data, cwd)
        key_b = json.dumps([self.data.name, "T5", "b" * 64, "quality"])
        review = {"kind": "review", "reviewOf": "T5", "reviewKind": "quality", "driver": "board", "cwd": cwd,
                  "goal": "independent quality review of T5", "engine": "codex", "mode": "plan"}
        # A: the review of the snapshot the thread is restored to; it ended with changes needed.
        seed["threads"]["T7"] = {**review, "id": "T7", "title": "quality review A", "reviewClaim": key_a,
                                 "reviewDone": True, "complete": True, "status": "done", "run": "idle"}
        # B: the review of the later snapshot, still running.
        seed["threads"]["T8"] = {**review, "id": "T8", "title": "quality review B", "reviewClaim": key_b,
                                 "status": "working", "run": "idle"}
        seed["threads"]["T5"].update(latestReview={"quality": "T8"}, waitingReview="T8")
        seed["threads"]["T5"].pop("hold", None)
        seed["reviewClaims"] = {key_a: "T7", key_b: "T8"}

    def test_restored_snapshot_joins_the_running_reviewer(self):
        reviewer = self.caller("T8")                     # B's real process, registered as its running run
        before = self.snapshot()
        assert before["threads"]["T8"]["pid"] == reviewer.pid
        self.request("/api/send", {"thread": "T5", "text": "Independent quality review"}, bearer=True)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            state = self.snapshot()
            asked = [m for m in state["messages"] if m["thread"] == "T5" and m.get("review") == "quality"]
            if asked and asked[-1]["state"] != "queued":
                break
            time.sleep(0.1)
        else:
            self.fail("the review request was never handled")
        msg = asked[-1]
        assert msg.get("reviewThread") == "T8", msg
        reviews = sorted(k for k, v in state["threads"].items() if v.get("kind") == "review")
        assert reviews == ["T7", "T8"], reviews
        b = state["threads"]["T8"]
        assert (b["pid"], b["run"]) == (reviewer.pid, "running")
        assert reviewer.poll() is None                   # B keeps its process
        assert state["threads"]["T5"]["waitingReview"] == "T8"
